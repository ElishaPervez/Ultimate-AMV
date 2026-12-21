"""Character Search's Gemini route: answer reading, error kinds, pieces and
captions, mapping answers back to scenes, pacing and the 429 wait, saved
answers, cancel, and one bad piece versus a bad key.

No request ever leaves this PC: every test hands the code a fake "post"
function. ffmpeg is faked too, except in the one test that builds a real
piece (skipped when the tools folder has no ffmpeg with the subtitles filter).
"""

import contextlib
import http.server
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from amv_charsearch import gemini_api, gemini_video  # noqa: E402
from amv_charsearch.scenes import scene_windows  # noqa: E402

KEY = "test-key-0123456789-never-shown"
JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 64 + b"\xff\xd9"


# -- helpers ---------------------------------------------------------------------

class FakeClock:
    """A clock that only moves when someone sleeps, shared by all threads."""

    def __init__(self, start=1_000_000.0):
        self.now = start
        self.lock = threading.Lock()
        self.slept = 0.0

    def __call__(self):
        with self.lock:
            return self.now

    def sleep(self, seconds):
        with self.lock:
            self.now += max(0.0, float(seconds))
            self.slept += max(0.0, float(seconds))


def scene_list(count, length=4.0):
    return [{"index": i, "start": i * length, "end": (i + 1) * length} for i in range(count)]


def answer_body(questions, score_for, tokens=1000):
    answers = {}
    for qid in questions:
        answers[qid] = {"noul": score_for(qid), "confidence": 0.99, "type": "noul"}
    return json.dumps({"answers": answers, "usage": {"total_input_tokens": tokens, "total_tokens": tokens + 5}})


def scene_of(qid):
    return int(qid.rsplit("_", 1)[1])


def even_scenes(qid):
    """Scenes with an even number are a yes."""
    return 0.93 if scene_of(qid) % 2 == 0 else 0.04


class FakePost:
    """Answers every request; `plan` can replace answers by request number
    (1 based) with (status, headers, text) or an exception."""

    def __init__(self, score_for=even_scenes, plan=None):
        self.score_for = score_for
        self.plan = dict(plan or {})
        self.calls = []
        self.lock = threading.Lock()

    def __call__(self, body, key, timeout):
        with self.lock:
            self.calls.append({"key": key, "questions": sorted(body["questions"]), "body": body})
            number = len(self.calls)
        planned = self.plan.get(number)
        if callable(planned):
            planned = planned(body)
        if isinstance(planned, Exception):
            raise planned
        if planned is not None:
            return planned
        return 200, {}, answer_body(body["questions"], self.score_for)


@pytest.fixture
def fake_tools(monkeypatch):
    """ffmpeg stand-in on a PC with no NVIDIA card: a piece is a few bytes, a
    still is a tiny whole JPEG. The list holds the pieces built."""
    built = []

    def run_tool(command, token, cwd=None, timeout=900.0, halted=None, strict=False):
        if token.cancelled():
            raise gemini_api.Cancelled()
        if "-hwaccel" in command:
            return "no CUDA-capable device is detected"
        if "-frames:v" in command:
            Path(command[-1]).write_bytes(JPEG)
        else:
            built.append(command)
            write_piece(command, cwd, b"fake mp4 " + str(len(built)).encode())
        return None

    monkeypatch.setattr(gemini_video, "run_tool", run_tool)
    return built


def write_piece(command, cwd, data):
    """What a finished piece command leaves behind: the mp4 and the pictures."""
    Path(cwd, command[command.index("+faststart") + 1]).write_bytes(data)
    wanted = next((part.count("not(gte(prev_t") for part in command if "select=" in part), 0)
    for number in range(wanted):
        Path(cwd, gemini_video.STILL_NAME % (number + 1)).write_bytes(JPEG)


def fake_mp4(frames, note=b""):
    """Bytes with a sample table that says `frames`, and the one-entry table
    of a chapter track, as PieceBuilder reads them."""
    return b"".join([b"mp4 ", note, b"stsz", bytes(8), frames.to_bytes(4, "big"), bytes(16),
                     b"stsz", bytes(8), (1).to_bytes(4, "big"), b"mdat", bytes(16)])


class FakeCard:
    """ffmpeg stand-in on a PC with an NVIDIA card. `plan` says how the card's
    pieces go, in order: None is a good one, a string is ffmpeg's error, an int
    is a piece with that many frames. `cannot` names files it can't read."""

    def __init__(self, plan=(), cannot=(), probe=None):
        self.plan, self.cannot, self.probe = list(plan), cannot, probe
        self.probes, self.gpu, self.software, self.singles = [], [], [], []

    def __call__(self, command, token, cwd=None, timeout=900.0, halted=None, strict=False):
        if halted is not None and halted():
            raise gemini_api.Cancelled()
        assert strict == ("-hwaccel" in command)      # error text alone fails a card read, never a software one
        source = command[command.index("-i") + 1]
        if command[-2] == "rawvideo":
            self.probes.append((source, timeout))
            if self.probe or Path(source).name in self.cannot:
                return self.probe or "Function not implemented"
            width, height = gemini_video.PROBE_SIZE
            Path(cwd, command[-1]).write_bytes(bytes(width * height * 3 // 2 * gemini_video.PROBE_FRAMES))
        elif "-hwaccel" in command:
            self.gpu.append((command, timeout))
            result = self.plan.pop(0) if self.plan else None
            write_piece(command, cwd, fake_mp4(result if isinstance(result, int) else 20, b"card"))
            return result if isinstance(result, str) else None
        elif "-frames:v" in command:
            self.singles.append(command)
            Path(command[-1]).write_bytes(JPEG)
        else:
            assert not list(Path(cwd).glob("still-*.jpg"))      # nothing left from a failed card read
            self.software.append(command)
            write_piece(command, cwd, fake_mp4(20, b"software"))
        return None


@pytest.fixture
def episode(tmp_path):
    path = tmp_path / "episode.mkv"
    path.write_bytes(b"not a real video, only its content is fingerprinted " * 50)
    return path


@pytest.fixture
def reference(tmp_path):
    path = tmp_path / "chinatsu.jpg"
    path.write_bytes(JPEG)
    return path


def request_for(tmp_path, episode, reference=None, kind="photo", **extra):
    request = {
        "searchId": "s1", "kind": kind, "tier": "free", "pieceSeconds": 20,
        "episodes": [{"episodeId": "ep-1", "episode": str(episode), "scenes": scene_list(30), "fps": 23.976}],
        "stateRoot": str(tmp_path / "gemini-state"), "cacheRoot": str(tmp_path / "scans"),
    }
    if kind == "photo":
        request["characters"] = [{"id": "c1", "role": "include", "images": [str(reference)]}]
    else:
        request["query"] = "close-up of eyes"
    request.update(extra)
    return request


def run(request, post, clock=None, token=None, environ=None):
    clock = clock or FakeClock()
    lines = []
    lock = threading.Lock()

    def emit(line):
        with lock:
            lines.append(json.loads(json.dumps(line)))

    code = gemini_video.run_gemini_search(
        request, emit, token=token, post=post, sleep=clock.sleep, clock=clock, wall=clock, ffmpeg="ffmpeg.exe",
        environ={gemini_api.KEY_ENV: KEY} if environ is None else environ)
    return code, lines


def of_type(lines, kind):
    return [line for line in lines if line.get("type") == kind]


# -- answers ---------------------------------------------------------------------

def test_the_yes_probability_is_noul_never_confidence():
    assert gemini_api.read_probability({"noul": 0.12, "confidence": 0.97}) == 0.12
    assert gemini_api.read_probability({"noul": 1}) == 1.0
    for bad in ({"confidence": 0.9}, {"noul": "0.5"}, {"noul": True}, {"noul": 1.4}, None, 0.5):
        with pytest.raises(ValueError):
            gemini_api.read_probability(bad)


def test_unreadable_answers_are_left_out_not_guessed():
    answers = gemini_video.normalise_answers({"p0_1": {"noul": 0.8}, "p0_2": {"confidence": 0.8}, "p0_3": {"noul": None}})
    assert answers == {"p0_1": 0.8}


def test_used_tokens_prefer_googles_count():
    assert gemini_api.used_tokens({"usage": {"total_input_tokens": 9000, "total_tokens": 9100}}, 5000) == 9000
    assert gemini_api.used_tokens({"usage": {}}, 5000) == 5000


# -- errors ----------------------------------------------------------------------

def google_error(code, message, status="", details=None):
    error = {"code": code, "message": message}
    if status:
        error["status"] = status
    if details:
        error["details"] = details
    return json.dumps({"error": error})


@pytest.mark.parametrize("status, text, kind", [
    (400, google_error(400, "API key not valid. Please pass a valid API key.", "INVALID_ARGUMENT"), "bad-key"),
    (401, google_error("authentication", "Invalid credentials"), "bad-key"),
    (403, google_error(403, "Permission denied", "PERMISSION_DENIED"), "bad-key"),
    (400, google_error(400, "User location is not supported for the API use.", "FAILED_PRECONDITION"), "region"),
    (403, google_error("permission_denied", "This country or region is not supported"), "region"),
    (400, google_error(400, "Billing is required for this model.", "FAILED_PRECONDITION"), "billing"),
    (402, google_error("payment_required", "Add credit"), "credit"),
    (402, google_error(402, "Your prepayment credits are depleted."), "credit"),
    (429, google_error(429, "Your prepayment credits are depleted.", "RESOURCE_EXHAUSTED"), "credit"),
    (404, google_error("model_not_found", "models/gemini-decision-2 is not found"), "model"),
    (503, google_error(503, "The model is overloaded.", "UNAVAILABLE"), "server"),
    (429, google_error("rate_limit_exceeded", "Too many tokens per minute"), "rate-limit"),
    (429, google_error(429, "Resource exhausted", "RESOURCE_EXHAUSTED", [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_input_token_count",
                         "quotaId": "GenerateContentInputTokensPerModelPerMinute-FreeTier"}]}]), "rate-limit"),
    (429, google_error("quota_exceeded", "Daily quota used up"), "daily-quota"),
    (429, google_error(429, "Resource exhausted", "RESOURCE_EXHAUSTED", [
        {"@type": "type.googleapis.com/google.rpc.QuotaFailure",
         "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}]}]), "daily-quota"),
    (413, google_error(413, "Request too large"), "refused"),
])
def test_google_errors_become_plain_kinds(status, text, kind):
    assert gemini_api.classify(status, text)[0] == kind


@contextlib.contextmanager
def local_server(answer):
    """A web server on this PC; answer(handler) replies to every request."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            answer(self)

        do_GET = do_POST

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()


def reply(handler, status, body=b"{}", **headers):
    handler.rfile.read(int(handler.headers.get("Content-Length") or 0))
    handler.send_response(status)
    for name, value in headers.items():
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_the_key_never_follows_a_redirect(monkeypatch, status):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    elsewhere = []
    with local_server(lambda handler: (elsewhere.append(dict(handler.headers)), reply(handler, 200))) as other, \
            local_server(lambda handler: reply(handler, status, Location=other)) as google:
        monkeypatch.setattr(gemini_api, "URL", google)
        assert gemini_api.default_post({"model": "x"}, KEY, 10)[0] == status
        # The search stops and says there is no connection to Google.
        client = gemini_api.DecisionClient(KEY, gemini_api.TokenWindow(10_000))
        with pytest.raises(gemini_api.DecisionError) as error:
            client.ask([gemini_api.text_part("x")], {"q_1": {"type": "noul", "instructions": "?"}}, 500)
        assert error.value.kind == "offline" and error.value.fatal and f"HTTP {status}" in error.value.detail
        assert gemini_api.check_key(KEY)[:2] == (False, "offline")
    assert elsewhere == []


def test_waiting_for_google_starts_when_the_upload_ends(monkeypatch):
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    received, answer_now = [], threading.Event()

    def google(handler):
        received.append(json.loads(handler.rfile.read(int(handler.headers["Content-Length"]))))
        handler.headers.replace_header("Content-Length", "0")
        answer_now.wait(10)
        reply(handler, 200, answer_body(received[0]["questions"], lambda _qid: 0.9).encode())

    stages = []

    def on_stage(name, **_details):
        stages.append(name)
        if name == "waiting":
            answer_now.set()        # Google answers only after the page was told we wait for it

    with local_server(google) as url:
        monkeypatch.setattr(gemini_api, "URL", url)
        client = gemini_api.DecisionClient(KEY, gemini_api.TokenWindow(10_000))
        parts = [gemini_api.text_part("x" * 3_000_000)]
        data = client.ask(parts, {"q_1": {"type": "noul", "instructions": "?"}}, 500, on_stage=on_stage)
    assert stages == ["sending", "waiting"] and data["answers"]["q_1"]["noul"] == 0.9
    assert received[0]["input"] == parts


def test_only_rate_limits_and_server_trouble_are_retried():
    assert gemini_api.classify(429, google_error("rate_limit_exceeded", "x")) == ("rate-limit", True)
    assert gemini_api.classify(500, "") == ("server", True)
    assert gemini_api.classify(401, "")[1] is False


def test_fatal_kinds_stop_the_whole_search():
    for kind in ("no-key", "bad-key", "region", "billing", "credit", "model", "daily-quota", "offline"):
        assert gemini_api.DecisionError(kind, "x").fatal
    for kind in ("rate-limit", "server", "refused", "answer"):
        assert not gemini_api.DecisionError(kind, "x").fatal


def test_wait_hint_comes_from_google_first():
    assert gemini_api.retry_delay(429, {"Retry-After": "7"}, "", 0) == 7.0
    retry_info = google_error(429, "slow down", "RESOURCE_EXHAUSTED",
                              [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "23s"}])
    assert gemini_api.retry_delay(429, {}, retry_info, 0) == 23.0
    assert gemini_api.retry_delay(429, {}, "", 0) == gemini_api.DEFAULT_RATE_WAIT
    assert gemini_api.retry_delay(503, {}, "", 1) == gemini_api.BACKOFF_SECONDS[1]


# -- pieces and captions ---------------------------------------------------------

def test_pieces_follow_scene_boundaries_and_the_short_tail_joins():
    windows = scene_windows(scene_list(31), 24.0)   # 124 s of 4 s scenes
    pieces = gemini_video.plan_pieces(windows, 40)
    # 40 s pieces of ten scenes; the last 4 s scene is too short alone and joins.
    assert [len(piece) for piece in pieces] == [10, 10, 11]
    flat = [w["index"] for piece in pieces for w in piece]
    assert flat == list(range(31))


def test_pieces_never_ask_more_than_googles_question_limit():
    windows = scene_windows(scene_list(1200, 0.5), 24.0)
    pieces = gemini_video.plan_pieces(windows, 10_000, questions_per_scene=2)
    assert all(len(piece) * 2 <= gemini_video.MAX_QUESTIONS for piece in pieces)
    assert sum(len(piece) for piece in pieces) == 1200


def test_captions_use_raw_times_inside_the_piece():
    windows = scene_windows([{"index": 40, "start": 120.0, "end": 125.5}, {"index": 41, "start": 125.5, "end": 131.25}], 23.976)
    text = gemini_video.captions(windows)
    assert "Dialogue: 0,0:00:00.00,0:00:05.50,N,,0,0,0,,CLIP 41" in text
    assert "Dialogue: 0,0:00:05.50,0:00:11.25,N,,0,0,0,,CLIP 42" in text
    assert gemini_video.ass_time(3725.456) == "1:02:05.45"


def test_a_caption_never_starts_after_its_scenes_first_frame():
    """Rounded up, the first frame after a cut still said the previous clip."""
    for frame in range(1, 3000):
        cut = frame * 1001 / 24000
        hours, minutes, seconds = gemini_video.ass_time(cut).split(":")
        shown = int(hours) * 3600 + int(minutes) * 60 + float(seconds)
        assert cut - 0.0101 < shown <= cut + 1e-6
    assert gemini_video.ass_time(5.5) == "0:00:05.50" and gemini_video.ass_time(0.29) == "0:00:00.29"


def mixed_questions(tmp_path, *texts, pictures=("chinatsu.jpg", "taiki.jpg")):
    """Characters (one picture each, different content) and typed questions."""
    raw = []
    for number, name in enumerate(pictures):
        path = tmp_path / name
        path.write_bytes(JPEG + name.encode())
        raw.append({"kind": "character", "id": f"c{number}", "name": Path(name).stem.title(), "images": [str(path)]})
    raw += [{"kind": "text", "text": text} for text in texts]
    return raw


def test_questions_name_each_scene_and_each_question(tmp_path):
    windows = scene_windows(scene_list(2), 24.0)
    questions = gemini_video.prepare_questions(mixed_questions(tmp_path, "close-up of eyes"), clear=False)
    plan = gemini_video.ask_plan(questions)
    assert [(prefix, label) for _q, prefix, label in plan] == [("p0", "Person A"), ("p1", "Person B"), ("t0", None)]
    asked = gemini_video.build_questions(windows, plan)
    assert sorted(asked) == ["p0_1", "p0_2", "p1_1", "p1_2", "t0_1", "t0_2"]
    assert asked["p1_2"]["instructions"] == "Is Person B on screen while the caption reads CLIP 2?"
    assert asked["t0_1"]["instructions"] == 'Does "close-up of eyes" describe what is on screen while the caption reads CLIP 1?'


def test_a_request_for_only_some_questions_labels_them_from_a(tmp_path):
    """Asking only Taiki (Chinatsu already answered): he is Person A of that request."""
    questions = gemini_video.prepare_questions(mixed_questions(tmp_path, "close-up of eyes"), clear=False)
    plan = gemini_video.ask_plan([questions[1]])
    assert [(q["name"], prefix, label) for q, prefix, label in plan] == [("Taiki", "p0", "Person A")]


def test_question_limits_and_the_same_question_twice(tmp_path):
    with pytest.raises(ValueError, match="1 to 6 questions"):
        gemini_video.prepare_questions(mixed_questions(tmp_path, "a", "b", "c", "d", "e"), clear=False)
    five = mixed_questions(tmp_path, pictures=("a.jpg", "b.jpg", "c.jpg", "d.jpg", "e.jpg"))
    with pytest.raises(ValueError, match="up to 4 characters"):
        gemini_video.prepare_questions(five, clear=False)
    with pytest.raises(ValueError, match="no words"):
        gemini_video.prepare_questions([{"kind": "text", "text": "   "}], clear=False)
    twice = gemini_video.prepare_questions([{"kind": "text", "text": "rain"}, {"kind": "text", "text": "rain"}], False)
    assert twice[0]["key"] == twice[1]["key"]
    assert len(gemini_video.ask_plan(twice)) == 1
    # Asked once, but each copy keeps its own slot, so the page's filters stay in step.
    piece = scene_windows(scene_list(2), 24.0)
    results = gemini_video.scene_results(piece, twice, {twice[0]["key"]: {"1": 0.7, "2": 0.1}})
    assert [scores for _scene, scores in results] == [[0.7, 0.7], [0.1, 0.1]]


def test_question_keys_follow_the_content_not_the_order(tmp_path):
    a = gemini_video.prepare_questions(mixed_questions(tmp_path, "close-up of eyes"), clear=False)
    b = gemini_video.prepare_questions(list(reversed(mixed_questions(tmp_path, "close-up of eyes"))), clear=False)
    assert {q["key"] for q in a} == {q["key"] for q in b}
    clear = gemini_video.prepare_questions(mixed_questions(tmp_path, "close-up of eyes"), clear=True)
    assert not {q["key"] for q in a} & {q["key"] for q in clear}


def test_typed_words_cannot_break_the_question():
    assert gemini_video.clean_query('  a "quoted"\n  thing ') == "a 'quoted' thing"


def test_the_piece_comes_after_the_reference_pictures(tmp_path):
    questions = gemini_video.prepare_questions(mixed_questions(tmp_path, pictures=("chinatsu.jpg",)), clear=False)
    parts = gemini_video.build_parts(b"video", gemini_video.ask_plan(questions))
    assert [part["type"] for part in parts] == ["text", "image", "text", "video", "text"]
    assert parts[3]["processing"] == {"type": "static", "fps": 1}
    assert parts[3]["resolution"] == "low"


def test_people_rules_only_when_a_character_is_asked(tmp_path):
    typed = gemini_video.prepare_questions([{"kind": "text", "text": "rain"}], clear=False)
    parts = gemini_video.build_parts(b"video", gemini_video.ask_plan(typed))
    assert [part["type"] for part in parts] == ["text", "video"]
    mixed = gemini_video.prepare_questions(mixed_questions(tmp_path, "rain", pictures=("chinatsu.jpg",)), clear=True)
    parts = gemini_video.build_parts(b"video", gemini_video.ask_plan(mixed), clear=True)
    rules = parts[-1]["text"]
    assert gemini_video.RULES in rules and gemini_video.CLEAR_PERSON in rules and gemini_video.CLEAR_TEXT in rules


# -- mapping answers to scenes ---------------------------------------------------

def test_answers_map_back_to_their_scenes_and_questions(tmp_path):
    windows = scene_windows(scene_list(3), 24.0)
    questions = gemini_video.prepare_questions(mixed_questions(tmp_path, "rain", pictures=("chinatsu.jpg",)), False)
    plan = gemini_video.ask_plan(questions)
    answers = {"p0_1": 0.9, "t0_1": 0.2, "p0_2": 0.1, "t0_2": 0.7, "p0_3": 0.6}   # t0_3 missing
    by_question = gemini_video.split_answers(windows, plan, answers)
    character, words = (q["key"] for q in questions)
    assert by_question == {character: {"1": 0.9, "2": 0.1, "3": 0.6}, words: {"1": 0.2, "2": 0.7}}
    assert gemini_video.is_complete(windows, by_question[character])
    assert not gemini_video.is_complete(windows, by_question[words])
    results = gemini_video.scene_results(windows, questions, by_question)
    assert [(scene["index"], scores) for scene, scores in results] == [(0, [0.9, 0.2]), (1, [0.1, 0.7]), (2, [0.6, None])]


# -- pacing and waiting ----------------------------------------------------------

def test_the_token_window_holds_requests_until_the_minute_frees_up(tmp_path):
    clock = FakeClock()
    window = gemini_api.TokenWindow(10_000, tmp_path / "window.json", clock=clock)
    entry, wait = window.try_reserve(8_000)
    assert entry is not None and wait == 0.0
    entry2, wait2 = window.try_reserve(8_000)
    assert entry2 is None and 60 < wait2 <= gemini_api.WINDOW_SECONDS
    # A second job sees the first one's tokens through the shared file.
    other = gemini_api.TokenWindow(10_000, tmp_path / "window.json", clock=clock)
    assert other.wait_seconds(8_000) > 60
    clock.sleep(gemini_api.WINDOW_SECONDS)
    assert window.try_reserve(8_000)[0] is not None


def test_a_429_waits_for_the_per_minute_limit_then_goes_again(tmp_path):
    clock = FakeClock()
    waits = []
    post = FakePost(plan={1: (429, {"Retry-After": "7"}, google_error("rate_limit_exceeded", "per minute"))})
    client = gemini_api.DecisionClient(KEY, gemini_api.TokenWindow(48_000, clock=clock), post=post, sleep=clock.sleep,
                                       clock=clock, on_wait=lambda reason, seconds: waits.append((reason, seconds)))
    data = client.ask([gemini_api.text_part("x")], {"p0_1": {"type": "noul", "instructions": "?"}}, 500)
    assert data["answers"]["p0_1"]["noul"] == 0.04
    assert waits == [("rate-limit", 7.0)]
    assert clock.slept >= 7.0
    assert len(post.calls) == 2 and client.requests == 2
    assert client.tokens == 1000


def test_a_daily_limit_is_not_waited_out():
    clock = FakeClock()
    post = FakePost(plan={1: (429, {}, google_error("quota_exceeded", "daily"))})
    client = gemini_api.DecisionClient(KEY, gemini_api.TokenWindow(48_000, clock=clock), post=post, sleep=clock.sleep,
                                       clock=clock)
    with pytest.raises(gemini_api.DecisionError) as raised:
        client.ask([gemini_api.text_part("x")], {"q_1": {"type": "noul", "instructions": "?"}}, 500)
    assert raised.value.kind == "daily-quota" and raised.value.fatal
    assert len(post.calls) == 1


def test_no_connection_retries_then_says_so_without_the_key():
    clock = FakeClock()
    post = FakePost(plan={n: OSError(f"connect failed for key {KEY}") for n in range(1, 10)})
    client = gemini_api.DecisionClient(KEY, gemini_api.TokenWindow(48_000, clock=clock), post=post, sleep=clock.sleep,
                                       clock=clock)
    with pytest.raises(gemini_api.DecisionError) as raised:
        client.ask([gemini_api.text_part("x")], {"q_1": {"type": "noul", "instructions": "?"}}, 500)
    assert raised.value.kind == "offline"
    assert len(post.calls) == gemini_api.NETWORK_RETRIES + 1
    assert KEY not in raised.value.detail and KEY not in str(raised.value)


# -- the whole search ------------------------------------------------------------

def test_a_photo_search_scores_every_scene_and_saves_the_answers(tmp_path, episode, reference, fake_tools):
    post = FakePost()
    code, lines = run(request_for(tmp_path, episode, reference), post)
    assert code == 0, lines
    started = of_type(lines, "started")[0]
    assert started["pieceCount"] == 6 and started["route"] == "gemini"
    clips = of_type(lines, "clip")
    assert sorted(clip["sceneIndex"] for clip in clips) == list(range(30))
    for clip in clips:
        assert clip["clipId"] == str(clip["sceneIndex"])
        # Raw times for export, padded times for preview.
        assert clip["sourceStart"] == clip["sceneIndex"] * 4.0
        assert clip["sourceEnd"] == (clip["sceneIndex"] + 1) * 4.0
        assert clip["start"] >= clip["sourceStart"] and clip["end"] < clip["sourceEnd"]
        expected = 0.93 if (clip["sceneIndex"] + 1) % 2 == 0 else 0.04
        assert clip["score"] == expected and clip["characters"] == [{"score": expected}]
        assert clip["cached"] is False and clip["detail"]["route"] == "gemini"
        # Stills only where the slider could ever show the scene.
        assert bool(clip["still"]) == (expected >= gemini_video.STILL_FLOOR)
    done = of_type(lines, "done")[0]
    assert done["requests"] == 6 and done["tokens"] == 6000
    assert done["scored"] == 30 and done["matchesAtDefault"] == 15 and done["failedPieces"] == 0
    assert of_type(lines, "progress")[-1]["percent"] == 100.0
    assert len(list((tmp_path / "gemini-state" / "answers").rglob("*.json"))) == 6
    # Every request carried the key in the header only, and the work folder is gone.
    assert all(call["key"] == KEY for call in post.calls)
    assert not any((tmp_path / "gemini-state" / "work").iterdir())
    assert KEY not in json.dumps(lines)


def test_the_same_search_again_never_sends_or_pays(tmp_path, episode, reference, fake_tools):
    request = request_for(tmp_path, episode, reference)
    first = FakePost()
    run(request, first)
    built = len(fake_tools)
    again = FakePost()
    code, lines = run(request, again)
    assert code == 0
    assert again.calls == [] and len(fake_tools) == built
    done = of_type(lines, "done")[0]
    assert done["replayedPieces"] == 6 and done["requests"] == 0 and done["tokens"] == 0
    clips = of_type(lines, "clip")
    assert len(clips) == 30 and all(clip["cached"] for clip in clips)


def test_saved_answers_are_reused_even_without_a_key(tmp_path, episode, reference, fake_tools):
    request = request_for(tmp_path, episode, reference)
    run(request, FakePost())
    code, lines = run(request, FakePost(), environ={})
    assert code == 0 and len(of_type(lines, "clip")) == 30


def test_a_different_picture_or_words_is_a_new_search(tmp_path, episode, reference, fake_tools):
    run(request_for(tmp_path, episode, reference), FakePost())
    other = tmp_path / "taiki.jpg"
    other.write_bytes(JPEG + b"different")
    post = FakePost()
    run(request_for(tmp_path, episode, other), post)
    assert len(post.calls) == 6
    typed = FakePost()
    code, lines = run(request_for(tmp_path, episode, kind="text"), typed)
    assert code == 0 and len(typed.calls) == 6
    assert all(qid.startswith("t0_") for call in typed.calls for qid in call["questions"])
    assert of_type(lines, "clip")[0]["characters"] == [{"score": of_type(lines, "clip")[0]["score"]}]


def test_opening_a_saved_search_only_replays(tmp_path, episode, reference, fake_tools):
    post = FakePost()
    code, lines = run(request_for(tmp_path, episode, reference, replayOnly=True), post)
    assert code == 0
    assert post.calls == [] and fake_tools == []
    done = of_type(lines, "done")[0]
    assert done["unanswered"] == 30 and done["scored"] == 0


def mixed_request(tmp_path, episode, questions):
    return request_for(tmp_path, episode, questions=questions)


def per_question(qid):
    """Characters: even scenes. Typed words: scenes that are a multiple of 3."""
    if qid.startswith("t"):
        return 0.88 if scene_of(qid) % 3 == 0 else 0.02
    return even_scenes(qid)


def test_a_mixed_search_asks_every_question_in_one_request_per_piece(tmp_path, episode, fake_tools):
    questions = mixed_questions(tmp_path, "close-up of eyes")   # Chinatsu, Taiki, typed
    post = FakePost(score_for=per_question)
    code, lines = run(mixed_request(tmp_path, episode, questions), post)
    assert code == 0, lines
    # 6 pieces: 6 requests, each with the piece once and all three questions for each of its 5 scenes.
    assert len(post.calls) == 6 and len(fake_tools) == 6
    for call in post.calls:
        prefixes = {qid.split("_")[0] for qid in call["questions"]}
        assert prefixes == {"p0", "p1", "t0"} and len(call["questions"]) == 15
        kinds = [part["type"] for part in call["body"]["input"]]
        assert kinds.count("video") == 1 and kinds.count("image") == 2
    clips = of_type(lines, "clip")
    assert len(clips) == 30
    for clip in clips:
        n = clip["sceneIndex"] + 1
        character = 0.93 if n % 2 == 0 else 0.04
        words = 0.88 if n % 3 == 0 else 0.02
        assert clip["characters"] == [{"score": character}, {"score": character}, {"score": words}]
        assert clip["score"] == max(character, words)
    done = of_type(lines, "done")[0]
    assert done["questions"] == 3 and done["requests"] == 6 and done["unanswered"] == 0
    # Saved per piece and question: 6 pieces x 3 questions.
    assert len(list((tmp_path / "gemini-state" / "answers").rglob("*.json"))) == 18


def test_adding_a_question_asks_only_the_new_one(tmp_path, episode, fake_tools):
    questions = mixed_questions(tmp_path, "close-up of eyes", pictures=("chinatsu.jpg",))
    run(mixed_request(tmp_path, episode, questions[:1]), FakePost(score_for=per_question))
    built = len(fake_tools)
    post = FakePost(score_for=per_question)
    code, lines = run(mixed_request(tmp_path, episode, questions), post)
    assert code == 0
    # Still one request per piece, carrying only the typed question and no reference picture;
    # the pieces themselves are the ones kept from the first search.
    assert len(post.calls) == 6 and len(fake_tools) == built == 6
    assert all(qid.startswith("t0_") for call in post.calls for qid in call["questions"])
    assert all(part["type"] != "image" for call in post.calls for part in call["body"]["input"])
    clips = of_type(lines, "clip")
    # The saved answers show at once (the new question still open), then the full lines.
    early = [clip for clip in clips if clip["cached"]]
    assert len(early) == 30 and all(clip["characters"][1]["score"] is None for clip in early)
    final = {clip["sceneIndex"]: clip for clip in clips if not clip["cached"]}
    assert len(final) == 30 and all(clip["characters"][1]["score"] is not None for clip in final.values())
    # A scene only the new question matched had no still (0.04 is under the floor); now it has one.
    floor = gemini_video.STILL_FLOOR
    only_new = [clip for clip in final.values() if clip["characters"][0]["score"] < floor <= clip["characters"][1]["score"]]
    assert only_new and all(clip["still"] for clip in only_new)
    assert not any(clip["still"] for clip in early if clip["characters"][0]["score"] < floor)
    # Asked again: nothing new, so no piece is built or sent.
    again = FakePost()
    code, lines = run(mixed_request(tmp_path, episode, questions), again)
    assert code == 0 and again.calls == [] and len(fake_tools) == 6
    assert of_type(lines, "done")[0]["replayedPieces"] == 6
    # The same typed question in another search is already answered too.
    words_only = FakePost()
    run(mixed_request(tmp_path, episode, questions[1:]), words_only)
    assert words_only.calls == []


def test_a_saved_search_opened_shows_the_answers_it_has(tmp_path, episode, fake_tools):
    questions = mixed_questions(tmp_path, "close-up of eyes", pictures=("chinatsu.jpg",))
    run(mixed_request(tmp_path, episode, questions[:1]), FakePost(score_for=per_question))
    post = FakePost()
    code, lines = run(mixed_request(tmp_path, episode, questions) | {"replayOnly": True}, post)
    assert code == 0 and post.calls == []
    clips = of_type(lines, "clip")
    assert len(clips) == 30 and all(clip["characters"][1]["score"] is None for clip in clips)
    assert of_type(lines, "done")[0]["unanswered"] == 30


def test_a_search_with_no_key_says_where_to_add_it(tmp_path, episode, reference, fake_tools):
    code, lines = run(request_for(tmp_path, episode, reference), FakePost(), environ={})
    assert code == 1
    error = of_type(lines, "search-error")[0]
    assert error["code"] == "no-key" and "Settings" in error["message"]


def test_a_429_in_a_search_shows_a_wait_and_carries_on(tmp_path, episode, reference, fake_tools):
    post = FakePost(plan={1: (429, {"Retry-After": "12"}, google_error("rate_limit_exceeded", "per minute"))})
    code, lines = run(request_for(tmp_path, episode, reference), post)
    assert code == 0
    waits = of_type(lines, "wait")
    assert waits and waits[0]["reason"] == "rate-limit" and waits[0]["seconds"] == 12.0
    assert len(of_type(lines, "clip")) == 30
    assert of_type(lines, "done")[0]["requests"] == 7


def test_one_refused_piece_does_not_end_the_search(tmp_path, episode, reference, fake_tools):
    def refuse_piece_three(body):
        if "p0_11" in body["questions"]:
            return 400, {}, google_error(400, "The video could not be processed.", "INVALID_ARGUMENT")
        return None

    post = FakePost(plan={n: refuse_piece_three for n in range(1, 20)})
    code, lines = run(request_for(tmp_path, episode, reference), post)
    assert code == 0
    errors = of_type(lines, "piece-error")
    assert len(errors) == 1 and errors[0]["piece"] == 3 and errors[0]["kind"] == "refused"
    assert errors[0]["from"] == 40.0 and errors[0]["to"] == 60.0
    done = of_type(lines, "done")[0]
    assert done["failedPieces"] == 1 and done["unanswered"] == 5 and done["scored"] == 25
    # The refused piece is asked again next time; the others are saved.
    retry = FakePost()
    run(request_for(tmp_path, episode, reference), retry)
    assert len(retry.calls) == 1


def test_a_bad_key_stops_the_search_once(tmp_path, episode, reference, fake_tools):
    post = FakePost(plan={n: (400, {}, google_error(400, "API key not valid.", "INVALID_ARGUMENT")) for n in range(1, 20)})
    code, lines = run(request_for(tmp_path, episode, reference), post)
    assert code == 1
    errors = of_type(lines, "search-error")
    assert len(errors) == 1 and errors[0]["code"] == "bad-key"
    assert of_type(lines, "piece-error") == [] and of_type(lines, "done") == []
    # The pieces already in flight may have gone out; nothing after the stop.
    assert len(post.calls) <= 4
    assert not list((tmp_path / "gemini-state" / "answers").rglob("*.json"))


def test_an_account_out_of_credit_stops_the_search_and_keeps_its_answers(tmp_path, episode, reference, fake_tools, monkeypatch):
    monkeypatch.setitem(gemini_api.TOKEN_BUDGET, "free", 1)     # one request at a time
    empty = (402, {}, google_error(402, "Your prepayment credits are depleted."))
    post = FakePost(plan={n: empty for n in range(3, 30)})
    code, lines = run(request_for(tmp_path, episode, reference), post)
    assert code == 1 and len(post.calls) == 3       # two answers, then one refusal: nothing is tried again
    errors = of_type(lines, "search-error")
    assert len(errors) == 1 and errors[0]["code"] == "credit" and "out of credit" in errors[0]["message"]
    assert of_type(lines, "wait")[-1]["reason"] == "pace" and of_type(lines, "piece-error") == []
    assert "HTTP 402" in [line for line in of_type(lines, "stage") if line["stage"] == "stopped"][0]["reason"]
    # The two answered parts stay saved: with credit again, only the other four are asked.
    again = FakePost()
    code, lines = run(request_for(tmp_path, episode, reference), again)
    assert code == 0 and len(again.calls) == 4 and of_type(lines, "done")[0]["replayedPieces"] == 2


def test_a_missing_episode_is_reported_and_the_rest_carry_on(tmp_path, episode, reference, fake_tools):
    request = request_for(tmp_path, episode, reference)
    request["episodes"].insert(0, {"episodeId": "gone", "episode": str(tmp_path / "gone.mkv"), "scenes": scene_list(3),
                                   "fps": 24.0})
    # One the desktop shell could not even hand over (its file is gone).
    request["leftOut"] = [{"episodeId": "moved", "message": "The episode file is missing."}]
    code, lines = run(request, FakePost())
    assert code == 0
    # Said after "started", which is where the page starts a run's problems from nothing.
    kinds = [line["type"] for line in lines]
    assert kinds[:3] == ["started", "episode-error", "episode-error"]
    assert [line["episodeId"] for line in of_type(lines, "episode-error")] == ["moved", "gone"]
    assert of_type(lines, "started")[0]["episodes"] == [{"episodeId": "ep-1", "scenes": 30, "pieces": 6}]
    assert len(of_type(lines, "clip")) == 30


# -- episodes unticked or removed while the search runs --------------------------

def two_episodes(tmp_path, episode, reference):
    """ep-1 has scenes 1 to 30, ep-2 scenes 101 to 130: a request's question
    ids say which episode it is for."""
    other = tmp_path / "other.mkv"
    other.write_bytes(b"another episode " * 50)
    request = request_for(tmp_path, episode, reference)
    scenes = [{**scene, "index": scene["index"] + 100} for scene in scene_list(30)]
    request["episodes"].append({"episodeId": "ep-2", "episode": str(other), "scenes": scenes, "fps": 23.976})
    return request


def asked_episode(questions):
    return "ep-2" if min(map(scene_of, questions)) > 100 else "ep-1"


@pytest.mark.parametrize("refused_first", [False, True], ids=["answered", "refused, would be sent again"])
def test_no_piece_of_an_unticked_episode_is_sent(tmp_path, episode, reference, fake_tools, monkeypatch, refused_first):
    # One request at a time, so what happens after the first one is certain.
    monkeypatch.setitem(gemini_api.TOKEN_BUDGET, "free", 1)
    token = gemini_video.JobToken()

    def untick(body):
        first = asked_episode(body["questions"])
        assert first == "ep-1"
        token.put({"type": "drop-episode", "episodeId": "ep-1"})
        return (429, {"Retry-After": "2"}, google_error("rate_limit_exceeded", "x")) if refused_first else None

    post = FakePost(plan={1: untick})
    code, lines = run(two_episodes(tmp_path, episode, reference), post, token=token)
    assert code == 0, lines
    asked = [asked_episode(call["questions"]) for call in post.calls]
    assert asked == ["ep-1"] + ["ep-2"] * 6
    dropped = [line["piece"] for line in of_type(lines, "stage") if line["stage"] == "dropped"]
    assert len(dropped) == (6 if refused_first else 5)
    # Not an error, and the other episode is whole.
    assert of_type(lines, "piece-error") == [] and of_type(lines, "done")[0]["failedPieces"] == 0
    assert len([clip for clip in of_type(lines, "clip") if clip["episodeId"] == "ep-2"]) == 30


def test_an_episode_unticked_before_the_job_read_its_request_is_never_sent(tmp_path, episode, reference, fake_tools):
    token = gemini_video.JobToken()
    token.put({"type": "drop-episode", "episodeId": "ep-1"})
    post = FakePost()
    code, _lines = run(two_episodes(tmp_path, episode, reference), post, token=token)
    assert code == 0 and {asked_episode(call["questions"]) for call in post.calls} == {"ep-2"}
    assert len(fake_tools) == 6     # nor is its video prepared


# -- live status -----------------------------------------------------------------

def test_each_piece_says_where_it_is(tmp_path, episode, reference, fake_tools):
    post = FakePost(plan={1: (503, {}, google_error(503, f"overloaded {KEY}", "UNAVAILABLE"))})
    code, lines = run(request_for(tmp_path, episode, reference, pieceSeconds=200), post)
    assert code == 0
    stages = of_type(lines, "stage")
    assert [line["stage"] for line in stages] == [
        "ready", "building", "built", "sending", "retry", "sending", "reading", "finished"]
    assert stages[0]["toAsk"] == 1
    assert all(line["episodeId"] == "ep-1" and line["piece"] == 1 and line["at"] >= 0 for line in stages[1:])
    retry = stages[4]
    assert retry["kind"] == "server" and "overloaded ***" in retry["reason"] and retry["wait"] > 0
    assert KEY not in json.dumps(lines)
    # A second search on the episode says its piece was made before.
    code, lines = run(request_for(tmp_path, episode, kind="text", pieceSeconds=200), FakePost())
    assert [line["stage"] for line in of_type(lines, "stage")][:3] == ["ready", "kept", "sending"]


def test_the_log_says_why_a_piece_failed(tmp_path, episode, reference, fake_tools, monkeypatch):
    refused = (400, {}, google_error(400, "The video could not be processed.", "INVALID_ARGUMENT"))
    _code, lines = run(request_for(tmp_path, episode, reference, pieceSeconds=200), FakePost(plan={1: refused}))
    failed = [line for line in of_type(lines, "stage") if line["stage"] == "failed"]
    assert len(failed) == 1 and "HTTP 400: The video could not be processed." in failed[0]["reason"]
    # A piece ffmpeg cannot make: its message is in the reason, the page gets plain words.
    monkeypatch.setattr(gemini_video, "run_tool", lambda *args, **kwargs: "moov atom not found")
    _code, lines = run(request_for(tmp_path, episode, reference, pieceSeconds=100), FakePost())
    failed = [line for line in of_type(lines, "stage") if line["stage"] == "failed"]
    assert failed and "moov atom not found" in failed[0]["reason"] and str(episode) in failed[0]["reason"]
    assert of_type(lines, "piece-error")[0]["message"] == "This part of the episode could not be read."


def test_a_page_loaded_again_gets_every_line_it_needs_once_more(tmp_path, episode, reference, fake_tools):
    token = gemini_video.JobToken()
    code, lines = run(request_for(tmp_path, episode, reference), FakePost(), token=token)
    assert code == 0 and not any(line.get("resent") for line in lines)
    before = len(lines)
    # run() keeps the job's own list: what a resend prints lands in it.
    token.put({"type": "resend"})
    again = lines[before:]
    assert all(line["resent"] for line in again) and again[0]["type"] == "started"
    assert len(of_type(again, "clip")) == 30
    progress = of_type(again, "progress")
    assert len(progress) == 1 and progress[0]["percent"] == 100.0     # only the newest: numbers never go back


def test_cancel_stops_an_answer_in_flight_and_saves_nothing(tmp_path, episode, reference, fake_tools):
    token = gemini_video.JobToken()
    in_flight = threading.Event()
    release = threading.Event()

    def hang(body):
        in_flight.set()
        release.wait(10)
        return 200, {}, answer_body(body["questions"], even_scenes)

    post = FakePost(plan={n: hang for n in range(1, 20)})
    threading.Thread(target=lambda: (in_flight.wait(10), token.cancel()), daemon=True).start()
    try:
        code, lines = run(request_for(tmp_path, episode, reference), post, token=token)
    finally:
        release.set()
    assert code == 2
    assert of_type(lines, "cancelled") and not of_type(lines, "done") and not of_type(lines, "search-error")
    assert not list((tmp_path / "gemini-state" / "answers").rglob("*.json"))
    assert not (tmp_path / "gemini-state" / "work").exists() or not any((tmp_path / "gemini-state" / "work").iterdir())


# -- key check and the command line ----------------------------------------------

def test_only_leftovers_of_ended_jobs_are_removed(tmp_path, episode, reference, fake_tools):
    """The app was closed in the middle of a search: the next one tidies up."""
    request = request_for(tmp_path, episode, reference)
    code, lines = run(request, FakePost())
    assert code == 0 and of_type(lines, "done")
    root = tmp_path / "gemini-state"
    saved = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    assert saved
    running = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE)
    ended = subprocess.Popen([sys.executable, "-c", ""])
    ended.wait(timeout=60)   # its handle is still open here, so its number is not given to another program
    try:
        keep = [root / "work" / name for name in (f"{running.pid}-1700000000", f"{os.getpid()}-1", "notes", f"{ended.pid}")]
        stale = root / "work" / f"{ended.pid}-1700000000"
        for folder in [*keep, stale]:
            (folder / "abc-000").mkdir(parents=True)
            (folder / "abc-000" / "piece.mp4").write_bytes(b"half")
        # Opening the saved search is enough, and nothing is sent.
        post = FakePost()
        code, _ = run({**request, "replayOnly": True}, post)
        assert code == 0 and not post.calls
        assert not stale.exists()
        assert all((folder / "abc-000" / "piece.mp4").is_file() for folder in keep)
        assert {path: path.read_bytes() for path in saved} == saved
    finally:
        running.communicate(b"\n", timeout=60)
    assert running.returncode == 0, "looking at it never ends it"


def test_key_check_reports_plain_results():
    ok = gemini_api.check_key(KEY, post=lambda body, key, timeout: (200, {}, answer_body(body["questions"], lambda q: 0.9)))
    assert ok[0] is True and ok[1] == "ok"
    bad = gemini_api.check_key(KEY, post=lambda body, key, timeout: (400, {}, google_error(400, "API key not valid.")))
    assert bad[:2] == (False, "bad-key")
    region = gemini_api.check_key(KEY, post=lambda *a: (400, {}, google_error(400, "User location is not supported for the API use.", "FAILED_PRECONDITION")))
    assert region[:2] == (False, "region")
    busy = gemini_api.check_key(KEY, post=lambda *a: (429, {}, google_error("rate_limit_exceeded", "slow")))
    assert busy[:2] == (True, "rate-limit")
    assert gemini_api.check_key("", post=lambda *a: pytest.fail("no request without a key"))[1] == "no-key"

    def offline(*args):
        raise OSError(f"no route for {KEY}")

    gone = gemini_api.check_key(KEY, post=offline)
    assert gone[:2] == (False, "offline") and KEY not in gone[2]


def test_the_key_check_command_takes_the_key_out_of_the_environment(monkeypatch, capsys):
    import charsearch_cli

    seen = []
    monkeypatch.setenv(gemini_api.KEY_ENV, KEY)
    monkeypatch.setattr(gemini_api, "default_post", lambda body, key, timeout: (
        seen.append(key), (200, {}, answer_body(body["questions"], lambda q: 0.9)))[1])
    code = charsearch_cli.main(["gemini-check"])
    out = capsys.readouterr().out
    line = json.loads([row for row in out.splitlines() if row.startswith("{")][-1])
    assert code == 0 and line == {"type": "key-check", "ok": True, "code": "ok", "message": line["message"]}
    assert seen == [KEY]
    assert gemini_api.KEY_ENV not in os.environ
    assert KEY not in out


def test_ffmpeg_never_sees_the_key(monkeypatch):
    monkeypatch.setenv(gemini_api.KEY_ENV, KEY)
    monkeypatch.setenv("GEMINI_API_KEY", KEY)
    env = gemini_video.child_env()
    assert KEY not in env.values()


# -- light on the PC -------------------------------------------------------------

def test_half_of_the_threads_stay_free():
    assert gemini_video.light_mask(0xFFF) == 0xFC0          # 12 threads: the last 6, whole cores
    assert gemini_video.light_mask(0xF) == 0xC
    assert gemini_video.light_mask(0b1) == 0b1              # never none
    assert gemini_video.light_mask(0b10110) == 0b10000      # only threads the job was given
    assert 1 <= gemini_video.decode_threads() <= 8


@pytest.mark.skipif(os.name != "nt", reason="Windows priorities and thread masks")
def test_the_job_runs_ffmpeg_below_normal_on_half_of_the_threads(tmp_path):
    """The job program's own steps in a process of its own: what its ffmpeg
    children really get."""
    child = ("import sys; sys.path.insert(0, {0!r})\n"
             "import ctypes\nfrom amv_charsearch import gemini_video as g\n"
             "k, process, mask = g._own_process_mask()\n"
             "open('seen.txt', 'w').write(f'{{k.GetPriorityClass(ctypes.c_void_p(process))}} {{mask}}')\n").format(str(BACKEND))
    (tmp_path / "child.py").write_text(child, encoding="utf-8")
    job = (f"import sys; sys.path.insert(0, {str(BACKEND)!r})\n"
           "from amv_charsearch import gemini_video as g\n"
           "before = g._own_process_mask()[2]\n"
           "g.keep_job_light()\n"
           f"print(before, g.run_tool([sys.executable, 'child.py'], g.JobToken(), cwd={str(tmp_path)!r}))\n")
    out = subprocess.run([sys.executable, "-I", "-c", job], capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    before, problem = out.stdout.strip().split(" ", 1)
    assert problem == "None", problem
    priority, mask = map(int, (tmp_path / "seen.txt").read_text().split())
    assert priority == gemini_video.BELOW_NORMAL_PRIORITY
    assert mask == gemini_video.light_mask(int(before))


def test_the_job_program_makes_itself_light(monkeypatch, tmp_path):
    import charsearch_cli

    order = []
    monkeypatch.setattr(gemini_video, "keep_job_light", lambda: order.append("light"))
    monkeypatch.setattr(charsearch_cli, "watch_stdin_for_cancel", lambda token, commands=None, poll=False: None)
    monkeypatch.setattr(gemini_video, "run_gemini_search", lambda *a, **k: order.append("search") or 0)
    monkeypatch.setattr(os, "_exit", lambda code: order.append(code))
    request = tmp_path / "request.json"
    request.write_text("{}", encoding="utf-8")
    charsearch_cli.main(["gemini", "--request", str(request)])
    assert order == ["light", "search", 0]


def test_pieces_and_pictures_together_stay_within_the_slots(tmp_path):
    token = gemini_video.JobToken()
    program = "import sys, time\ntime.sleep(0.4)\nopen(sys.argv[1], 'w').close()\n"
    threads = [threading.Thread(target=gemini_video.run_tool,
                                args=([sys.executable, "-I", "-c", program, str(tmp_path / f"ran-{number}")], token))
               for number in range(5)]
    most = 0
    for thread in threads:
        thread.start()
    while any(thread.is_alive() for thread in threads):
        most = max(most, len(token.processes))
        time.sleep(0.01)
    assert len(list(tmp_path.glob("ran-*"))) == 5
    assert most == gemini_video.TOOLS_AT_ONCE


def test_cancel_and_halt_reach_a_running_tool_and_a_waiting_one():
    for use_cancel in (True, False):
        token = gemini_video.JobToken()
        token.slots = threading.Semaphore(1)
        stop = threading.Event()
        ended = []

        def job():
            try:
                gemini_video.run_tool([sys.executable, "-I", "-c", "import time; time.sleep(30)"], token,
                                      halted=lambda: token.cancelled() or stop.is_set())
            except gemini_api.Cancelled:
                ended.append(time.monotonic())

        threads = [threading.Thread(target=job) for _ in range(2)]
        for thread in threads:
            thread.start()
        while not token.processes:
            time.sleep(0.01)
        asked = time.monotonic()
        token.cancel() if use_cancel else stop.set()
        for thread in threads:
            thread.join(10)
        assert len(ended) == 2 and max(ended) - asked < 2.0
        assert not token.processes


def test_saved_answers_keep_their_keys(tmp_path):
    """The exact names saved answers had before pieces could be read by the
    graphics card (2026-12-19). A change here means every answer people paid
    for is asked again."""
    windows = scene_windows([{"index": 0, "start": 0.0, "end": 5.0}, {"index": 1, "start": 5.0, "end": 12.0}], 23.976)
    settings = {"width": 854, "height": 480, "band": 80, "fps": 1, "crf": 34, "detail": "low", "codec": "libx264"}
    assert gemini_video.video_settings_for(34) == settings
    assert gemini_video.piece_key("f" * 64, windows, settings) == "9cde13eb4e7556d4fa7e1de401ec9b0f"
    assert gemini_video.question_key("text", {"text": "rain"}, False) == "5060ccf1725acea6e9e9bdc2"
    assert gemini_video.question_key("character", {"pictures": ["a" * 64]}, True) == "61f48b414694014cb4ecee8b"


# -- reading with the graphics card, software when it can't ----------------------

def two_scenes():
    return scene_windows([{"index": 0, "start": 100.0, "end": 105.0}, {"index": 1, "start": 105.0, "end": 112.0}], 23.976)


def test_both_reads_draw_the_caption_before_the_one_frame_per_second():
    piece = two_scenes()
    software = gemini_video.piece_command("ffmpeg", "ep.mkv", piece, "clips.ass", "p.mp4")
    card = gemini_video.piece_command("ffmpeg", "ep.mkv", piece, "clips.ass", "p.mp4", gpu=True)
    for command in (software, card):
        before, after = command[:command.index("-i")], command[command.index("-i"):]
        assert before[before.index("-ss") + 1] == "100.0000" and after[after.index("-t") + 1] == "12.0000"
        # Reading ends just after the piece, never at the end of the episode.
        assert before[before.index("-t") + 1] == "14.0000"
        chain = command[command.index("-vf") + 1]
        assert chain.endswith("subtitles=clips.ass,fps=1")
        assert command[command.index("-c:v") + 1] == "libx264"      # never the card's encoder
    assert "-hwaccel" not in software and "cuda" not in " ".join(software)
    at = card.index("-hwaccel")
    assert at < card.index("-i") and card[at:at + 4] == ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
    # Scaled on the card, then copied back.
    chain = card[card.index("-vf") + 1]
    assert chain.index("scale_cuda=w='trunc(min(854,") < chain.index("hwdownload") < chain.index("pad=")


def test_pictures_of_the_wanted_scenes_come_with_the_piece():
    piece = two_scenes()
    for gpu in (False, True):
        command = gemini_video.piece_command("ffmpeg", "ep.mkv", piece, "clips.ass", "p.mp4", gpu=gpu, stills=piece[1:])
        graph = command[command.index("-filter_complex") + 1]
        middle = (piece[1]["start"] + piece[1]["end"]) / 2 - 100.0
        assert graph.count("select=") == 1 and f"gte(t,{middle:.4f})" in graph
        assert "subtitles=clips.ass,fps=1[piece]" in graph
        assert command[-1] == gemini_video.STILL_NAME and "p.mp4" in command


def test_the_card_reads_every_piece_when_it_can(tmp_path, episode, reference, monkeypatch):
    card = FakeCard()
    monkeypatch.setattr(gemini_video, "run_tool", card)
    code, lines = run(request_for(tmp_path, episode, reference), FakePost())
    assert code == 0
    # One short real read of the file, then one read per piece, and no picture made on its own.
    assert len(card.probes) == 1 and len(card.gpu) == 6 and card.software == [] and card.singles == []
    assert card.probes[0][1] <= 20 and all(timeout <= 60 for _command, timeout in card.gpu)
    done = of_type(lines, "done")[0]
    assert (done["builtPieces"], done["gpuPieces"], done["reusedPieces"]) == (6, 6, 0)
    assert all(bool(clip["still"]) == (clip["score"] >= gemini_video.STILL_FLOOR) for clip in of_type(lines, "clip"))


def test_a_pc_without_the_card_reads_everything_in_software(tmp_path, episode, reference, monkeypatch):
    card = FakeCard(probe="no CUDA-capable device is detected")
    monkeypatch.setattr(gemini_video, "run_tool", card)
    code, lines = run(request_for(tmp_path, episode, reference), FakePost())
    assert code == 0 and len(card.probes) == 1 and card.gpu == [] and len(card.software) == 6
    assert len(of_type(lines, "clip")) == 30 and of_type(lines, "piece-error") == []


def test_a_file_the_card_cannot_read_does_not_hold_back_the_others(tmp_path, episode, reference, monkeypatch):
    other = tmp_path / "hi10p.mkv"
    other.write_bytes(b"another episode " * 99)
    request = request_for(tmp_path, episode, reference)
    request["episodes"].insert(0, {**request["episodes"][0], "episodeId": "ep-0", "episode": str(other)})
    card = FakeCard(cannot=("hi10p.mkv",))
    monkeypatch.setattr(gemini_video, "run_tool", card)
    code, _lines = run(request, FakePost())
    assert code == 0 and len(card.probes) == 2 and len(card.software) == 6 and len(card.gpu) == 6


@pytest.mark.parametrize("trouble", ["CUDA_ERROR_UNKNOWN: unknown error", gemini_video.STALLED, 3],
                         ids=["error", "hang", "frames missing"])
def test_a_piece_the_card_fails_on_is_read_in_software_once(tmp_path, episode, reference, monkeypatch, trouble):
    card = FakeCard(plan=[None, trouble])
    monkeypatch.setattr(gemini_video, "run_tool", card)
    post = FakePost()
    code, lines = run(request_for(tmp_path, episode, reference), post)
    assert code == 0 and of_type(lines, "piece-error") == []
    # The second piece is read again in software, and so is the rest of that episode.
    assert len(card.gpu) == 2 and len(card.software) == 5
    again = card.gpu[1][0]
    assert again[again.index("-ss") + 1] == card.software[0][card.software[0].index("-ss") + 1]
    # No piece lost or asked twice, and the failed file is never what is sent or kept.
    assert len(post.calls) == 6
    assert sorted(clip["sceneIndex"] for clip in of_type(lines, "clip")) == list(range(30))
    kept = [path.read_bytes() for path in (tmp_path / "scans").rglob("*.mp4")]
    assert len(kept) == 6 and sum(b"card" in data for data in kept) == 1


def test_a_hang_or_two_failures_leave_the_card_alone_for_good(tmp_path):
    piece = two_scenes()

    def builder_after(card):
        made = gemini_video.PieceBuilder("ffmpeg", gemini_video.JobToken())
        for number in range(4):
            folder = tmp_path / f"{id(card)}-{number}"
            folder.mkdir()
            made.build(f"episode-{number}.mkv", piece, folder)
        return made

    for plan, reads in (([gemini_video.STALLED], 1), (["error", "error"], 2), (["error", None, None, None], 4)):
        card = FakeCard(plan=plan)
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(gemini_video, "run_tool", card)
            assert builder_after(card).built == 4
        assert len(card.gpu) == reads


def test_stopping_the_search_is_not_taken_for_a_card_failure(tmp_path, monkeypatch):
    stop = threading.Event()
    card = FakeCard()

    def run_tool(command, *args, **kwargs):
        if "-hwaccel" in command and command[-2] != "rawvideo":
            stop.set()
            raise gemini_api.Cancelled()
        return card(command, *args, **kwargs)

    monkeypatch.setattr(gemini_video, "run_tool", run_tool)
    builder = gemini_video.PieceBuilder("ffmpeg", gemini_video.JobToken(), halted=stop.is_set)
    with pytest.raises(gemini_api.Cancelled):
        builder.build("episode.mkv", two_scenes(), tmp_path)
    assert card.software == [] and not builder.gpu_off


def test_error_text_with_a_success_code_fails_only_a_strict_run():
    """What ffmpeg does when the card loses frames midway: it complains and exits 0."""
    command = [sys.executable, "-I", "-c", "import sys; sys.stderr.write('Could not find ref')"]
    assert gemini_video.run_tool(command, gemini_video.JobToken()) is None
    assert gemini_video.run_tool(command, gemini_video.JobToken(), strict=True) == "Could not find ref"
    assert gemini_video.run_tool([sys.executable, "-I", "-c", ""], gemini_video.JobToken(), strict=True) is None


def test_a_tool_that_hangs_is_stopped_at_its_time_limit():
    started = time.monotonic()
    problem = gemini_video.run_tool([sys.executable, "-I", "-c", "import time; time.sleep(30)"], gemini_video.JobToken(),
                                    timeout=0.3)
    assert problem == gemini_video.STALLED and time.monotonic() - started < 5


# -- pieces kept for the next search ---------------------------------------------

def kept_pieces(tmp_path):
    return sorted((tmp_path / "scans").glob("*/gemini-pieces/*.mp4"))


def test_a_second_search_with_other_questions_builds_no_piece(tmp_path, episode, reference, fake_tools):
    first = FakePost()
    run(request_for(tmp_path, episode, reference), first)
    assert len(fake_tools) == 6 and len(kept_pieces(tmp_path)) == 6
    second = FakePost()
    code, lines = run(request_for(tmp_path, episode, kind="text"), second)
    assert code == 0 and len(second.calls) == 6 and len(fake_tools) == 6
    done = of_type(lines, "done")[0]
    assert done["builtPieces"] == 0 and done["reusedPieces"] == 6

    def videos(post):
        return sorted(part["data"] for call in post.calls for part in call["body"]["input"] if part["type"] == "video")

    assert videos(second) == videos(first)


def test_other_scenes_or_quality_build_new_pieces(tmp_path, episode, reference, fake_tools):
    request = request_for(tmp_path, episode, reference)
    run(request, FakePost())
    run({**request, "crf": 30}, FakePost())
    assert len(fake_tools) == 12
    moved = scene_list(30)
    moved[2]["end"] = moved[3]["start"] = 12.5      # inside the first piece only
    code, lines = run({**request, "episodes": [{**request["episodes"][0], "scenes": moved}]}, FakePost())
    done = of_type(lines, "done")[0]
    assert code == 0 and done["builtPieces"] == 1 and len(fake_tools) == 13


def test_the_kept_pieces_key_follows_everything_that_shapes_the_video(monkeypatch):
    piece = two_scenes()
    key = gemini_video.PieceStore.key(piece, 34)
    assert key == gemini_video.PieceStore.key(two_scenes(), 34)
    others = {gemini_video.PieceStore.key(piece, 30), gemini_video.PieceStore.key(piece[:1], 34),
              gemini_video.PieceStore.key([piece[0], {**piece[1], "index": 7}], 34)}
    monkeypatch.setattr(gemini_video, "ASS_HEAD", gemini_video.ASS_HEAD.replace("Arial,78", "Arial,60"))
    others.add(gemini_video.PieceStore.key(piece, 34))
    monkeypatch.setattr(gemini_video, "PIECE_FPS", 2)
    others.add(gemini_video.PieceStore.key(piece, 34))
    assert len(others) == 5 and key not in others


def test_an_interrupted_or_damaged_piece_is_never_used(tmp_path, episode, reference, fake_tools, monkeypatch):
    request = request_for(tmp_path, episode, reference)
    # Cancelled while the first piece is being built: nothing is kept.
    token = gemini_video.JobToken()
    real = gemini_video.run_tool

    def half_built(command, *args, **kwargs):
        if "+faststart" in command and "-hwaccel" not in command:
            Path(kwargs["cwd"], "piece.mp4").write_bytes(b"half a pie")
            token.cancel()
            raise gemini_api.Cancelled()
        return real(command, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(gemini_video, "run_tool", half_built)
        code, _lines = run(request, FakePost(), token=token)
    assert code == 2 and kept_pieces(tmp_path) == []
    # The disk fills up while a piece is kept: the search goes on without keeping it.
    with monkeypatch.context() as patch:
        def full(source, target, _replace=os.replace):
            if "gemini-pieces" in str(target):
                raise OSError(28, "No space left on device")
            return _replace(source, target)

        patch.setattr(os, "replace", full)
        code, _lines = run(request, FakePost())
    assert code == 0 and kept_pieces(tmp_path) == []
    assert not list((tmp_path / "scans").rglob("*.part"))
    # Cut short, or other bytes: built again quietly, the bad files gone.
    run(request_for(tmp_path, episode, kind="text"), FakePost())
    built = len(fake_tools)
    files = kept_pieces(tmp_path)
    files[0].write_bytes(files[0].read_bytes()[:5])
    files[1].write_bytes(b"x" * files[1].stat().st_size)
    files[2].unlink()
    code, lines = run(request_for(tmp_path, episode, questions=[{"kind": "text", "text": "rain"}]), FakePost())
    assert code == 0 and len(fake_tools) == built + 3 and of_type(lines, "piece-error") == []
    assert of_type(lines, "done")[0]["reusedPieces"] == 3
    assert len(kept_pieces(tmp_path)) == 6 and b"x" * 5 not in b"".join(p.read_bytes() for p in kept_pieces(tmp_path))


def test_the_least_recently_used_pieces_go_first(tmp_path):
    store = gemini_video.PieceStore(tmp_path, limit=3500)
    for number, fingerprint in enumerate(("aa", "aa", "bb")):
        store.save(fingerprint, f"key{number}", bytes([number]) * 1000)
        path = next(store.folder(fingerprint).glob(f"key{number}.*"))
        os.utime(path, (1000 + number, 1000 + number))
    assert store.load("aa", "key0") == b"\x00" * 1000       # used now, so key1 is the oldest
    store.in_use.add("key1")                                # but key1 is being sent
    store.save("cc", "key3", b"\x03" * 1000)
    assert store.load("bb", "key2") is None
    assert [store.load(f, k) is not None for f, k in (("aa", "key0"), ("aa", "key1"), ("cc", "key3"))] == [True] * 3


def test_pieces_are_kept_inside_the_episodes_saved_scan(tmp_path):
    """Where Clear cache (the whole folder) and the offer after removing an
    episode (its fingerprint's folder) already delete."""
    store = gemini_video.PieceStore(tmp_path)
    store.save("ab12", "key", b"data")
    (path,) = (tmp_path / "ab12" / "gemini-pieces").iterdir()
    assert path.name.startswith("key.") and path.suffix == ".mp4"


def test_pictures_are_made_once_for_every_search(tmp_path, episode, reference, monkeypatch):
    card = FakeCard()
    monkeypatch.setattr(gemini_video, "run_tool", card)
    run(request_for(tmp_path, episode, reference), FakePost())
    # Other questions match other scenes: their pictures came with the pieces.
    code, lines = run(request_for(tmp_path, episode, kind="text"), FakePost(score_for=lambda _qid: 0.9))
    assert code == 0 and card.singles == [] and all(clip["still"] for clip in of_type(lines, "clip"))
    # Pictures lost while the pieces stayed: made one by one, as before.
    for path in (tmp_path / "scans").glob("*/gemini-stills/*.jpg"):
        path.unlink()
    code, lines = run(request_for(tmp_path, episode, kind="text"), FakePost())
    assert code == 0 and len(card.singles) == 30 and all(clip["still"] for clip in of_type(lines, "clip"))


# -- a pause for clips that would get no picture ---------------------------------

def clips_at(*frames, first=72, fps=24000 / 1001):
    """A piece whose clips meet at these frames, counted from its start."""
    return [{**window, "fps": fps} for window in scene_windows(
        [{"index": i, "start": (first + a) / fps, "end": (first + b) / fps} for i, (a, b) in enumerate(zip(frames, frames[1:]))],
        fps)]


# Pictures are taken at frames 12, 36, 60, 84, 108 and 132 (half past each
# second). None falls in clip 1 (the piece's first), in 3, 4 and 5 (three in a
# row) or in 7 (its last).
PAUSED_FRAMES = (0, 9, 62, 68, 74, 82, 140, 150)
PAUSED_CLIPS = [1, 3, 4, 5, 7]


def held_numbers(piece):
    return [gemini_video.scene_number(scene) for scene in gemini_video.held_clips(piece)]


def test_only_clips_that_get_no_picture_of_their_own_are_held():
    assert held_numbers(clips_at(*PAUSED_FRAMES)) == PAUSED_CLIPS
    assert held_numbers(clips_at(0, 100, 240)) == held_numbers(clips_at(0, 14)) == []
    # Its only picture would be the raw first frame, which still shows the clip before it.
    assert held_numbers(clips_at(0, 83, 90, 200)) == [2]
    # An episode whose frame rate is not known works too.
    assert held_numbers([{**scene, "fps": None} for scene in clips_at(*PAUSED_FRAMES)]) == PAUSED_CLIPS


def test_a_piece_without_pauses_keeps_its_names_and_its_command():
    """The names are the ones the version before the pauses gave (2026-12-22)."""
    piece = clips_at(0, 100, 240)
    settings = gemini_video.video_settings_for(34)
    assert gemini_video.piece_key("f" * 64, piece, settings, gemini_video.held_clips(piece)) == "25b18cca84cc225567f064af0a733acd"
    assert gemini_video.PieceStore.key(piece, 34) == "12bea9e38a9eab875bbaed4e40616822"
    command = gemini_video.piece_command("ffmpeg", "ep.mkv", piece, "clips.ass", "p.mp4")
    assert "setpts" not in " ".join(command)
    assert command[command.index("-i"):][command[command.index("-i"):].index("-t") + 1] == "10.0100"


def test_pauses_change_the_sent_video_only_and_give_it_new_names():
    piece = clips_at(*PAUSED_FRAMES)
    start = piece[0]["sourceStart"]
    for gpu in (False, True):
        command = gemini_video.piece_command("ffmpeg", "ep.mkv", piece, "clips.ass", "p.mp4", gpu=gpu, stills=piece)
        graph = command[command.index("-filter_complex") + 1]
        pauses = "+".join(f"gte(T,{(piece[n - 1]['start'] + piece[n - 1]['end']) / 2 - start:.4f})" for n in PAUSED_CLIPS)
        assert f"subtitles=clips.ass,setpts='PTS+({pauses})/TB',fps=1[piece]" in graph      # after the caption
        # Read, sent, pictures: only the sent video is longer, by a second per pause.
        lengths = [float(command[at + 1]) for at, part in enumerate(command) if part == "-t"]
        assert lengths == pytest.approx([8.25625, 11.25625, 6.25625], abs=0.001)
    settings = gemini_video.video_settings_for(34)
    names = {gemini_video.piece_key("f" * 64, piece, settings, held) for held in ((), piece[:1], piece[2:5])}
    assert len(names) == 3


def scenes_with_short_ones():
    """Like scene_list(30), with scenes 2, 3 and 4 between two pictures."""
    cuts = [0, 4.6, 4.9, 5.15, 5.4, *range(8, 108, 4)]
    return [{"index": i, "start": a, "end": b} for i, (a, b) in enumerate(zip(cuts, cuts[1:]))]


def paused_request(tmp_path, episode, reference=None, **extra):
    request = request_for(tmp_path, episode, reference, **extra)
    request["episodes"][0]["scenes"] = scenes_with_short_ones()
    return request


def scores(lines):
    return {line["sceneIndex"] + 1: (line["sourceStart"], line["sourceEnd"], line["score"]) for line in of_type(lines, "clip")}


def test_a_held_clips_answer_goes_to_that_clip(tmp_path, episode, reference, fake_tools):
    code, lines = run(paused_request(tmp_path, episode, reference), FakePost())
    assert code == 0 and sum("setpts" in " ".join(command) for command in fake_tools) == 1
    expected = {scene["index"] + 1: (scene["start"], scene["end"], 0.93 if scene["index"] % 2 else 0.04)
                for scene in scenes_with_short_ones()}
    assert scores(lines) == expected


def test_answers_from_before_the_pauses_are_never_asked_again(tmp_path, episode, reference, fake_tools, monkeypatch):
    questions = [{"kind": "text", "text": "rain"}]
    request = paused_request(tmp_path, episode, questions=questions)
    with monkeypatch.context() as before:
        before.setattr(gemini_video, "held_clips", lambda piece: [])
        first = FakePost()
        _code, old_lines = run(request, first)
    pieces = len(first.calls)
    assert pieces == len(fake_tools) and not any("setpts" in " ".join(command) for command in fake_tools)

    again = FakePost()
    code, lines = run(request, again)
    assert code == 0 and again.calls == [] and scores(lines) == scores(old_lines)
    assert of_type(lines, "done")[0]["replayedPieces"] == pieces

    # Another question: only that one is asked, and only the piece with pauses is built again.
    more = {**request, "questions": [*questions, {"kind": "text", "text": "a sunset"}]}
    post = FakePost()
    code, lines = run(more, post)
    assert code == 0 and len(post.calls) == pieces and len(fake_tools) == pieces + 1
    assert all(qid.startswith("t0_") for call in post.calls for qid in call["questions"])
    assert all("a sunset" in question["instructions"] for call in post.calls for question in call["body"]["questions"].values())
    last = FakePost()
    code, lines = run(more, last)
    assert code == 0 and last.calls == [] and of_type(lines, "done")[0]["unanswered"] == 0


def test_a_card_that_leaves_out_the_pauses_is_not_trusted(tmp_path, monkeypatch):
    card = FakeCard(plan=[6])     # the frames the piece had before its five pauses
    monkeypatch.setattr(gemini_video, "run_tool", card)
    builder = gemini_video.PieceBuilder("ffmpeg.exe", gemini_video.JobToken())
    builder.build("ep.mkv", clips_at(*PAUSED_FRAMES), tmp_path)
    assert builder.on_gpu == 0 and len(card.software) == 1


def test_a_real_piece_pauses_on_the_held_clips(tmp_path, monkeypatch):
    np = pytest.importorskip("numpy")
    ffmpeg = _ffmpeg_with_subtitles()
    stub = types.ModuleType("clip_cli")
    stub._tie_to_this_process = lambda process: None
    monkeypatch.setitem(sys.modules, "clip_cli", stub)

    def build(name, source, piece, stills=()):
        folder = tmp_path / name
        folder.mkdir()
        (folder / "clips.ass").write_text(gemini_video.captions(piece), encoding="utf-8")
        command = gemini_video.piece_command(ffmpeg, source, piece, "clips.ass", "piece.mp4", stills=stills)
        assert gemini_video.run_tool(command, gemini_video.JobToken(), cwd=str(folder)) is None
        raw = subprocess.run([ffmpeg, "-v", "error", "-i", str(folder / "piece.mp4"), "-map", "0:v", "-vf", "extractplanes=y",
                              "-f", "rawvideo", "-pix_fmt", "gray", "-"], capture_output=True, timeout=60).stdout
        return np.frombuffer(raw, np.uint8).reshape(-1, 560, 854).astype(int)

    def make(name, seconds, light):
        path = tmp_path / name
        subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"nullsrc=size=320x180:rate=24000/1001:duration={seconds},format=yuv420p,geq=lum='{light}':cb=128:cr=128",
                        "-c:v", "ffv1", str(path)], check=True, timeout=120)
        return path

    # Every clip has its own grey. A raw start is the clip before's last frame, as scene detection gives it.
    piece = clips_at(*PAUSED_FRAMES)
    source = make("source.mkv", 14, "16+24*(" + "+".join(f"gt(N,{72 + frame})" for frame in PAUSED_FRAMES) + ")")
    # What each caption looks like: the same clips, a whole second each.
    whole = [{**scene, "sourceStart": float(n), "sourceEnd": n + 1.0, "start": n + 0.1, "end": n + 0.9} for n, scene in enumerate(piece)]
    bands = build("captions", make("grey.mkv", 10, "128"), whole)[:, :80]
    assert len(bands) == len(piece)

    def shown(frames):
        greys = [round((int(np.median(frame[200:400, 300:500])) - 16) / 24) for frame in frames]
        captions = [None if frame[:80].max() < 100 else int(np.abs(bands - frame[:80]).mean(axis=(1, 2)).argmin()) + 1
                    for frame in frames]
        return greys, captions

    held = build("held", source, piece)
    greys, captions = shown(held)
    assert greys == captions == [1, 2, 2, 2, 3, 4, 5, 6, 6, 6, 7]
    # The scene pictures made in the same pass change nothing.
    assert np.array_equal(build("with-pictures", source, piece, piece), held)
    assert len(list((tmp_path / "with-pictures").glob("still-*.jpg"))) == len(piece)
    # Every picture sent before is still there, in the same order.
    monkeypatch.setattr(gemini_video, "held_clips", lambda _piece: [])
    assert shown(build("before", source, piece)) == ([2, 2, 2, 6, 6, 6], [2, 2, 2, 6, 6, 6])


# -- one real piece --------------------------------------------------------------

def _ffmpeg_with_subtitles():
    from amv_charsearch.frames import find_tool

    try:
        ffmpeg = find_tool("ffmpeg")
    except FileNotFoundError:
        pytest.skip("no ffmpeg in the tools folder")
    filters = subprocess.run([ffmpeg, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=60).stdout
    if " subtitles " not in filters:
        pytest.skip("this ffmpeg has no subtitles filter")
    return ffmpeg


def test_a_real_piece_is_854_by_560_at_one_frame_per_second(tmp_path, monkeypatch):
    ffmpeg = _ffmpeg_with_subtitles()
    # The real clip_cli ties this process to its ffmpeg kill job: not wanted in a test run.
    stub = types.ModuleType("clip_cli")
    stub._tie_to_this_process = lambda process: None
    monkeypatch.setitem(sys.modules, "clip_cli", stub)
    source = tmp_path / "source.mkv"
    # With chapters, as most episodes have: they become a second track of the piece.
    chapters = tmp_path / "chapters.txt"
    chapters.write_text(";FFMETADATA1\n" + "".join(
        f"[CHAPTER]\nTIMEBASE=1/1\nSTART={start}\nEND={start + 6}\ntitle=Part\n" for start in (0, 6)), encoding="utf-8")
    subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "testsrc=size=640x480:rate=24000/1001:duration=12", "-i", str(chapters), "-map_chapters", "1",
                    "-c:v", "mpeg4", "-q:v", "4", str(source)], check=True, timeout=120)
    windows = scene_windows([{"index": 0, "start": 0.0, "end": 5.0}, {"index": 1, "start": 5.0, "end": 12.0}], 23.976)
    folder = tmp_path / "piece"
    folder.mkdir()
    (folder / "clips.ass").write_text(gemini_video.captions(windows), encoding="utf-8")
    problem = gemini_video.run_tool(gemini_video.piece_command(ffmpeg, source, windows, "clips.ass", "piece.mp4"),
                                    gemini_video.JobToken(), cwd=str(folder))
    assert problem is None
    ffprobe = str(Path(ffmpeg).with_name(Path(ffmpeg).name.replace("ffmpeg", "ffprobe")))
    if not Path(ffprobe).is_file():
        ffprobe = shutil.which("ffprobe") or pytest.skip("no ffprobe")
    probe = json.loads(subprocess.run([ffprobe, "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                                       "stream=width,height,nb_read_frames", "-of", "json", str(folder / "piece.mp4")],
                                      capture_output=True, text=True, timeout=60).stdout)["streams"][0]
    assert (probe["width"], probe["height"]) == (854, 560)
    assert int(probe["nb_read_frames"]) == 12
    data = (folder / "piece.mp4").read_bytes()
    assert data.count(b"stsz") == 2 and gemini_video.mp4_frames(data) == 12
    # With pictures: the same video, frame for frame, and one whole picture per scene.
    problem = gemini_video.run_tool(gemini_video.piece_command(ffmpeg, source, windows, "clips.ass", "both.mp4",
                                                               stills=windows), gemini_video.JobToken(), cwd=str(folder))
    assert problem is None
    pictures = sorted(folder.glob("still-*.jpg"))
    assert len(pictures) == 2 and all(gemini_video.cache.is_complete_jpeg(path) for path in pictures)

    def frame_hashes(name):
        return subprocess.run([ffmpeg, "-v", "error", "-i", str(folder / name), "-map", "0:v", "-f", "framemd5", "-"],
                              capture_output=True, text=True, timeout=60).stdout

    assert frame_hashes("both.mp4") == frame_hashes("piece.mp4")


# -- the job program, started the way the desktop shell starts it ----------------
# Its input is a pipe that stays open. On Windows, loading a compiled library
# while the cancel reader sat in a read on that pipe froze every search before
# its first piece (2026-12-19).

def start_with_open_input(arguments, env=None):
    return subprocess.Popen([sys.executable, "-I", *map(str, arguments)], cwd=str(BACKEND.parent), env=env,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def finish(child, seconds, what):
    # Read while it runs, as the desktop shell does: a full output pipe would block the job.
    read = {}
    readers = [threading.Thread(target=lambda name=name: read.update({name: getattr(child, name).read()}), daemon=True)
               for name in ("stdout", "stderr")]
    for reader in readers:
        reader.start()
    try:
        child.wait(seconds)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
        raise AssertionError(f"{what} froze with its input pipe left open (no end after {seconds} s).") from None
    for reader in readers:
        reader.join(10)
    child.stdin.close()
    return read["stdout"].decode("utf-8"), read["stderr"].decode("utf-8", "replace")


def test_video(ffmpeg, path, seconds, rate=24):
    subprocess.run([ffmpeg, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
                    f"testsrc=size=320x240:rate={rate}:duration={seconds}", "-c:v", "mpeg4", str(path)],
                   check=True, timeout=120)
    return path


test_video.__test__ = False     # a helper, not a test


def start_gemini_job(tmp_path, request, google_url):
    # The real entry point; only Google's address is swapped, for this machine.
    launcher = tmp_path / "launcher.py"
    launcher.write_text(
        "import runpy, sys\n"
        f"sys.path.insert(0, {str(BACKEND)!r})\n"
        "from amv_charsearch import gemini_api\n"
        f"gemini_api.URL = {google_url!r}\n"
        "sys.argv = sys.argv[1:]\n"
        "runpy.run_path(sys.argv[0], run_name='__main__')\n", encoding="utf-8")
    request_file = tmp_path / "gemini-request.json"
    request_file.write_text(json.dumps(request), encoding="utf-8")
    # No graphics card for this run: a test must not depend on (or disturb) the PC's own.
    env = dict(os.environ, NO_PROXY="127.0.0.1", CUDA_VISIBLE_DEVICES="-1", **{gemini_api.KEY_ENV: KEY})
    return start_with_open_input([launcher, BACKEND / "charsearch_cli.py", "gemini", "--request", request_file], env)


def job_lines(output):
    return [json.loads(line) for line in output.splitlines() if line.startswith("{")]


def test_the_job_program_searches_with_its_input_left_open(tmp_path):
    source = test_video(_ffmpeg_with_subtitles(), tmp_path / "source.mkv", 8)
    asked = []

    def google(handler):
        body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
        handler.headers.replace_header("Content-Length", "0")
        asked.append(handler.headers["x-goog-api-key"])
        reply(handler, 200, answer_body(body["questions"], lambda _qid: 0.9).encode())

    request = request_for(tmp_path, source, kind="text")
    request["episodes"][0].update(scenes=scene_list(2), fps=24.0)
    with local_server(google) as url:
        output, errors = finish(start_gemini_job(tmp_path, request, url), 60, "The Gemini search")
    lines = job_lines(output)
    assert lines and lines[-1]["type"] == "done", (lines, errors[-2000:])
    assert asked == [KEY] and len(of_type(lines, "clip")) == 2
    assert [line["stage"] for line in of_type(lines, "stage")] == [
        "ready", "building", "built", "sending", "waiting", "reading", "finished"]
    assert KEY not in output + errors


def test_unticking_an_episode_reaches_the_running_job_program(tmp_path):
    """The whole way: the line the desktop shell writes, a fake Google that
    counts, and an episode of 8 pieces unticked while the first ones are out."""
    ffmpeg = _ffmpeg_with_subtitles()
    first, second = (test_video(ffmpeg, tmp_path / name, 80, rate) for name, rate in (("a.mkv", 12), ("b.mkv", 10)))
    asked, first_asked, answer_now = [], threading.Event(), threading.Event()

    def google(handler):
        body = json.loads(handler.rfile.read(int(handler.headers["Content-Length"])))
        handler.headers.replace_header("Content-Length", "0")
        asked.append(asked_episode(body["questions"]))
        first_asked.set()
        answer_now.wait(30)
        reply(handler, 200, answer_body(body["questions"], lambda _qid: 0.9).encode())

    request = request_for(tmp_path, first, kind="text", pieceSeconds=10)
    request["episodes"][0].update(scenes=scene_list(8, 10.0), fps=12.0)
    scenes = [{**scene, "index": scene["index"] + 100} for scene in scene_list(8, 10.0)]
    request["episodes"].append({"episodeId": "ep-2", "episode": str(second), "scenes": scenes, "fps": 10.0})
    with local_server(google) as url:
        child = start_gemini_job(tmp_path, request, url)
        assert first_asked.wait(40)
        child.stdin.write(b'{"type":"drop-episode","episodeId":"ep-1"}\n')
        child.stdin.flush()
        time.sleep(1.0)
        sent_before = asked.count("ep-1")
        answer_now.set()
        output, errors = finish(child, 60, "The Gemini search")
    lines = job_lines(output)
    assert lines and lines[-1]["type"] == "done", (lines, errors[-2000:])
    # At most the four requests that were already open; not one more of ep-1 after the untick.
    assert 1 <= sent_before <= 4 and asked.count("ep-1") == sent_before
    assert asked.count("ep-2") == 8 and lines[-1]["failedPieces"] == 0
    dropped = [line for line in of_type(lines, "stage") if line["stage"] == "dropped"]
    assert len(dropped) == 8 - sent_before and {line["episodeId"] for line in dropped} == {"ep-1"}


WATCHER = f"""import sys, time
sys.path.insert(0, {str(BACKEND)!r})
import charsearch_cli

class Token:
    stopped = False
    def cancel(self):
        self.stopped = True

token = Token()
charsearch_cli.watch_stdin_for_cancel(token, grace_seconds=60, poll=True)
time.sleep(0.5)
"""


def test_a_library_can_load_while_the_input_is_watched():
    child = start_with_open_input(["-c", WATCHER + "import numpy\nprint('loaded', token.stopped)"])
    output, errors = finish(child, 60, "Loading numpy")
    assert output.split() == ["loaded", "False"], errors[-2000:]


@pytest.mark.parametrize("parts, close", [((b"can", b"cel\n"), False), ((b"cancel\n",), True)],
                         ids=["in two halves", "then the pipe closes"])
def test_cancel_is_heard(parts, close):
    child = start_with_open_input(["-c", WATCHER + (
        "end = time.monotonic() + 10\n"
        "while not token.stopped and time.monotonic() < end:\n    time.sleep(0.05)\n"
        "print('stopped', token.stopped)")])
    for part in parts:
        child.stdin.write(part)
        child.stdin.flush()
        if not close:
            time.sleep(0.4)
    if close:
        child.stdin.close()
    output, errors = finish(child, 60, "The cancel watcher")
    assert output.split() == ["stopped", "True"], errors[-2000:]


def test_a_closed_input_does_not_cancel():
    child = start_with_open_input(["-c", WATCHER + "time.sleep(1)\nprint('stopped', token.stopped)"])
    child.stdin.close()
    child.wait(60)
    assert child.stdout.read().split() == [b"stopped", b"False"]
