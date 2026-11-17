"""Character search: frame reader, pipeline, search job, matchers, scoring.

Runs on tiny synthetic videos made by ffmpeg (skipped when ffmpeg is not
available). No network, no GPU, no real detector: a fake detector finds one
"character" in the middle of every frame.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from amv_charsearch import cache, evaluate, frames  # noqa: E402
from amv_charsearch.matchers import available_matchers  # noqa: E402
from amv_charsearch.matchers.base import ClipNumbers, DailyLimitReached, RateLimiter, UsageCounter  # noqa: E402
from amv_charsearch.pipeline import CancelToken, load_numbers, save_numbers  # noqa: E402
from amv_charsearch.search import run_search  # noqa: E402

FPS = "24000/1001"


def _ffmpeg():
    try:
        return frames.find_tool("ffmpeg")
    except FileNotFoundError:
        found = shutil.which("ffmpeg")
        if not found:
            pytest.skip("ffmpeg is not available")
        return found


def _make_video(path, colours, seconds=2):
    """One solid colour per segment, 23.976 fps, Matroska (whole-millisecond
    timestamps, the case that used to lose frames)."""
    ffmpeg = _ffmpeg()
    inputs, labels = [], []
    for number, colour in enumerate(colours):
        inputs += ["-f", "lavfi", "-i", f"color=c={colour}:s=160x120:r={FPS}:d={seconds}"]
        labels.append(f"[{number}:v]")
    graph = "".join(labels) + f"concat=n={len(colours)}:v=1:a=0[v]"
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", graph,
               "-map", "[v]", "-c:v", "mpeg4", "-q:v", "2", "-g", "12", str(path)]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=120)
    return path


@pytest.fixture(scope="module")
def videos(tmp_path_factory):
    folder = tmp_path_factory.mktemp("charsearch_videos")
    return {
        "episode": _make_video(folder / "episode.mkv", ["red", "blue", "red", "green"]),
        "red": _make_video(folder / "red.mkv", ["red"], 1),
        "blue": _make_video(folder / "blue.mkv", ["blue"], 1),
        "green": _make_video(folder / "green.mkv", ["green"], 1),
    }


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    import amv_audio.config as config

    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    monkeypatch.setenv("ULTIMATE_AMV_TOOLS_DIR", str(Path(_ffmpeg_dir())))
    return tmp_path / "state"


def _ffmpeg_dir():
    try:
        return Path(frames.find_tool("ffmpeg")).parent
    except FileNotFoundError:
        found = shutil.which("ffmpeg")
        return Path(found).parent if found else Path(".")


class FakeDetector:
    providers = ["FakeProvider"]

    def __init__(self):
        self.calls = 0

    def detect(self, image, confidence=None, iou=None):
        self.calls += 1
        w, h = image.size
        return [([w // 4, h // 4, 3 * w // 4, 3 * h // 4], "person", 0.9)]


def _factory(made):
    def make():
        detector = FakeDetector()
        made.append(detector)
        return detector

    return make


def _request(episode, root, reference=("0",), matcher="colour-standin", **extra):
    request = {
        "episode": str(episode),
        "clips": [{"id": str(n), "start": n * 2.0, "end": n * 2.0 + 2.0} for n in range(4)],
        "reference": {"clipIds": list(reference), "images": []},
        "matcher": matcher, "detector": "person", "device": "cpu", "searchId": "s1", "cacheRoot": str(root),
    }
    request.update(extra)
    return request


def _run(request, made=None, cancel=None, on_line=None):
    lines = []

    def emit(payload):
        json.dumps(payload)  # every line must be JSON
        lines.append(payload)
        if on_line:
            on_line(payload)

    code = run_search(request, emit, cancel, detector_factory=_factory(made if made is not None else []))
    return code, lines


# -- frame reader ---------------------------------------------------------------

def test_reader_returns_frames_at_exact_midpoints_between_frames(videos):
    """Regression: wanted times exactly between two frames used to vanish."""
    info = frames.probe_video(videos["episode"])
    step = 1001 / 24000
    times = [round((k + 0.5) * step, 6) for k in range(3, 150, 7)]
    results = list(frames.read_frames(videos["episode"], [(t, t) for t in times], info, (160, 120), workers=2))
    assert sorted(t for t, _tags, _array, _reason in results) == sorted(times)
    assert all(array is not None for _t, _tags, array, _reason in results)


def test_reader_reports_unavailable_frames_with_a_reason(videos):
    info = frames.probe_video(videos["red"])
    results = list(frames.read_frames(videos["red"], [(0.5, "a"), (30.0, "late")], info, (160, 120)))
    by_tag = {tags[0]: (array, reason) for _t, tags, array, reason in results}
    assert by_tag["a"][0] is not None
    assert by_tag["late"][0] is None and "no frame" in by_tag["late"][1]


def test_reader_gives_each_tag_of_a_shared_time(videos):
    info = frames.probe_video(videos["red"])
    results = list(frames.read_frames(videos["red"], [(0.5, "x"), (0.5, "y")], info, (160, 120)))
    assert len(results) == 1 and sorted(results[0][1]) == ["x", "y"]


def test_reader_picks_the_right_colour(videos):
    info = frames.probe_video(videos["episode"])
    results = {tags[0]: array for _t, tags, array, _r in
               frames.read_frames(videos["episode"], [(1.0, "red"), (3.0, "blue")], info, (160, 120))}
    assert results["red"][..., 0].mean() > 200 and results["red"][..., 2].mean() < 60
    assert results["blue"][..., 2].mean() > 200 and results["blue"][..., 0].mean() < 60


# -- search job -------------------------------------------------------------------

def test_search_streams_one_line_per_clip_and_reuses_saved_work(videos, tmp_path):
    made = []
    code, lines = _run(_request(videos["episode"], tmp_path / "cache"), made)
    assert code == 0
    kinds = [line["type"] for line in lines]
    assert kinds[0] == "started" and kinds[-1] == "done"
    clips = [line for line in lines if line["type"] == "clip"]
    assert sorted(line["clipId"] for line in clips) == ["0", "1", "2", "3"]
    scores = {line["clipId"]: line["score"] for line in clips}
    assert scores["2"] > scores["1"] and scores["2"] > scores["3"]  # red matches red
    assert all(0.0 <= value <= 1.0 for value in scores.values())
    first = clips[0]
    assert first["status"] == "scored" and first["cutoutCounts"] == [1, 1, 1]
    assert first["best"]["box"] is not None and first["cached"] is False
    assert lines[-1]["counts"]["framesRead"] == 12 and made[0].calls == 12

    # A different character on the same episode: no video, no detector, no describe.
    made2 = []
    code, lines = _run(_request(videos["episode"], tmp_path / "cache", reference=("1",)), made2)
    assert code == 0
    done = lines[-1]
    assert done["counts"]["framesRead"] == 0 and done["counts"]["detectorRuns"] == 0
    assert done["counts"]["numbersComputed"] == 0 and not made2
    scores = {line["clipId"]: line["score"] for line in lines if line["type"] == "clip"}
    assert scores["1"] > scores["0"]

    # The same search again: every clip answered from saved scores.
    code, lines = _run(_request(videos["episode"], tmp_path / "cache", reference=("1",)))
    assert all(line["cached"] for line in lines if line["type"] == "clip")


def test_decoded_stills_are_dropped_once_saved(videos, tmp_path, monkeypatch):
    """Memory: a clip's decoded stills must not outlive their save. They used
    to stay in the reader's bookkeeping until the whole episode was read
    (about 8 MB per scene, 3 GB over an episode)."""
    import gc
    import weakref

    from amv_charsearch.pipeline import EpisodeStore

    original = EpisodeStore.save_frames
    saved_refs = []   # weak references to every still saved so far, per clip
    alive_later = []  # how many stills of EARLIER clips were still alive at each save

    def tracking_save(self, clip_key, spec, items, **kwargs):
        gc.collect()
        alive_later.append(sum(1 for refs in saved_refs for ref in refs if ref() is not None))
        saved_refs.append([weakref.ref(array) for _i, _t, array, _r in items if array is not None])
        return original(self, clip_key, spec, items, **kwargs)

    monkeypatch.setattr(EpisodeStore, "save_frames", tracking_save)
    code, lines = _run(_request(videos["episode"], tmp_path / "cache"))
    assert code == 0, lines[-1]
    assert len(saved_refs) == 4 and all(len(refs) == 3 for refs in saved_refs)
    # The clip saved just before may still be on its way to the detector;
    # anything older must be gone.
    assert all(alive <= 3 for alive in alive_later), alive_later


class BatchingDetector(FakeDetector):
    """Like a GPU detector: several frames per model call."""

    providers = ["CUDAExecutionProvider", "CPUExecutionProvider"]
    device = "gpu"
    batch_size = 5

    def __init__(self):
        super().__init__()
        self.batches = []

    def prepare_input(self, image):
        return image

    def detect_prepared(self, inputs, sizes):
        self.batches.append(len(inputs))
        return [self.detect(image) for image in inputs]


def test_gpu_request_whose_detector_fell_back_reports_cpu(videos, tmp_path):
    """AGENTS.md: report the provider that really ran, not the one asked for."""
    code, lines = _run(_request(videos["episode"], tmp_path / "cache", device="gpu"))
    assert code == 0
    done = lines[-1]
    assert done["devices"]["detector"] == "cpu"
    assert any("could not use CUDA" in line.get("message", "") for line in lines if line["type"] == "log")


def test_batched_detector_gives_the_same_scores_and_reports_gpu(videos, tmp_path):
    code, plain = _run(_request(videos["episode"], tmp_path / "plain"))
    detector, lines = BatchingDetector(), []
    request = _request(videos["episode"], tmp_path / "batched", device="gpu")
    code2 = run_search(request, lines.append, detector_factory=lambda: detector)
    assert code == 0 and code2 == 0
    assert sum(detector.batches) == 12 and max(detector.batches) > 1
    scores = lambda run: {l["clipId"]: (l["score"], l["cutoutCounts"]) for l in run if l["type"] == "clip"}  # noqa: E731
    assert scores(lines) == scores(plain)
    assert lines[-1]["devices"]["detector"] == "gpu" and lines[-1]["counts"]["detectorRuns"] == 12


def test_search_cancel_stops_with_a_cancelled_line(videos, tmp_path):
    token = CancelToken()

    def on_line(line):
        if line["type"] == "clip":
            token.cancel()

    code, lines = _run(_request(videos["episode"], tmp_path / "cache"), cancel=token, on_line=on_line)
    assert code == 2
    assert lines[-1]["type"] == "cancelled"
    assert len([line for line in lines if line["type"] == "clip"]) < 4
    assert not [p for p in token.processes if p.poll() is None]


def test_unknown_matcher_fails_clearly(videos, tmp_path):
    code, lines = _run(_request(videos["episode"], tmp_path / "cache", matcher="nope"))
    assert code == 1 and lines[-1]["type"] == "error"
    assert "Unknown matcher 'nope'" in lines[-1]["message"] and "colour-standin" in lines[-1]["message"]


def test_bad_request_fails_clearly(videos, tmp_path):
    code, lines = _run(_request(videos["episode"], tmp_path / "cache", reference=()))
    assert code == 1 and "1 to 10" in lines[-1]["message"]


def test_web_shaped_matcher_counts_usage_and_reports_batch_errors(videos, tmp_path):
    code, lines = _run(_request(videos["episode"], tmp_path / "cache", matcher="web-standin"))
    assert code == 0
    assert lines[-1]["usage"]["requests"] >= 1 and lines[-1]["usage"]["tokens"] > 0
    clips = [line for line in lines if line["type"] == "clip"]
    assert all(line["best"]["cutout"] is None for line in clips)  # judged whole frames

    code, lines = _run(_request(videos["episode"], tmp_path / "cache2", matcher="web-standin",
                                matcherSettings={"failEvery": 1}))
    errors = [line for line in lines if line["type"] == "clip" and line["status"] == "error"]
    assert code == 0 and errors and "pretend web request failed" in errors[0]["error"]
    assert errors[0]["score"] is None


def test_reference_picture_works(videos, tmp_path):
    from PIL import Image

    picture = tmp_path / "ref.png"
    Image.new("RGB", (64, 64), (0, 0, 255)).save(picture)
    request = _request(videos["episode"], tmp_path / "cache", reference=())
    request["reference"] = {"clipIds": [], "images": [str(picture)]}
    code, lines = _run(request)
    scores = {line["clipId"]: line["score"] for line in lines if line["type"] == "clip"}
    assert code == 0 and scores["1"] > scores["0"]


# -- matcher plumbing ----------------------------------------------------------------

def test_both_stand_ins_are_registered():
    assert {"colour-standin", "web-standin"} <= set(available_matchers())


def test_numbers_round_trip_without_pickle(tmp_path):
    path = tmp_path / "n.npz"
    save_numbers(path, ClipNumbers({"hists": np.ones((2, 3), dtype=np.float32)}, {"rows": [[0, None], [1, 2]]}))
    loaded = load_numbers(path)
    assert loaded.arrays["hists"].shape == (2, 3) and loaded.meta == {"rows": [[0, None], [1, 2]]}


def test_rate_limiter_waits_for_the_minute_window_and_stops_at_the_daily_limit(tmp_path):
    now = [0.0]
    slept = []

    def sleep(seconds):
        slept.append(seconds)
        now[0] += seconds

    limiter = RateLimiter(requests_per_minute=2, tokens_per_minute=100, requests_per_day=3,
                          state_file=tmp_path / "usage.json", clock=lambda: now[0], sleep=sleep)
    limiter.acquire(10)
    limiter.acquire(10)
    limiter.acquire(10)  # third request in the same minute has to wait
    assert now[0] >= 60
    with pytest.raises(DailyLimitReached):
        limiter.acquire(10)
    again = RateLimiter(requests_per_day=3, state_file=tmp_path / "usage.json")
    with pytest.raises(DailyLimitReached):  # the day count survives a restart
        again.acquire()


def test_usage_counter_adds_up():
    usage = UsageCounter()
    usage.add(requests=1, tokens=500, images=3)
    usage.add(requests=2)
    assert usage.snapshot() == {"requests": 3, "tokens": 500, "images": 3}


# -- scoring -------------------------------------------------------------------------------

def _labelled_set(root, videos):
    """kaguya = red, chika = blue; one clip shows both; none = green."""
    layout = {
        "kaguya": [("ref kaguya.mkv", "red"), ("k1.mkv", "red"), ("k2.mkv", "red")],
        "Chika Fujiwara": [("chika one.mkv", "blue"), ("chika two.mkv", "blue")],
        "kaguya+Chika Fujiwara": [("both.mkv", "red")],
        "none": [("ゴミ.mkv", "green"), ("notes.txt", None)],
    }
    set_dir = root / "set one"
    for folder, files in layout.items():
        (set_dir / folder).mkdir(parents=True)
        for name, colour in files:
            target = set_dir / folder / name
            if colour is None:
                target.write_text("not a video", encoding="utf-8")
            else:
                shutil.copyfile(videos[colour], target)
    return set_dir


def test_read_set_parses_labels_refs_and_skips_non_video(videos, tmp_path):
    set_dir = _labelled_set(tmp_path / "labelled", videos)
    files, characters, notes = evaluate.read_set(set_dir)
    assert len(files) == 7
    assert set(characters) == {"kaguya", "chika fujiwara"}
    assert [f["name"] for f in characters["kaguya"]["references"]] == ["kaguya/ref kaguya.mkv"]
    assert characters["chika fujiwara"]["references"][0]["name"] == "Chika Fujiwara/chika one.mkv"
    assert "No file starting with 'ref'" in characters["chika fujiwara"]["notes"][0]
    assert any("notes.txt" in note for note in notes)


def test_bad_folders_give_clear_messages(tmp_path):
    (tmp_path / "empty").mkdir()
    with pytest.raises(evaluate.ScoringError, match="empty"):
        evaluate.find_sets(tmp_path / "empty")
    with pytest.raises(evaluate.ScoringError, match="not a character name"):
        evaluate.parse_label("kaguya++")
    assert evaluate.parse_label("none") == []
    assert evaluate.parse_label(" a + b ") == ["a", "b"]


def test_score_folder_writes_side_by_side_results(videos, tmp_path):
    from amv_charsearch.pipeline import SearchSettings

    _labelled_set(tmp_path / "labelled", videos)
    settings = SearchSettings(matcher="colour-standin", device="cpu", root=str(tmp_path / "cache"))
    written = evaluate.score_folder_command(tmp_path / "labelled", settings, tmp_path / "results", log=lambda m: None,
                                            detector_factory=lambda: FakeDetector())
    json_path, text_path, summary = written[0]
    assert json_path.name == "set-one.colour-standin.score.json" and json_path.parent == tmp_path / "results"
    assert result_detection(json_path) == (7, 7)
    result = json.loads(json_path.read_text(encoding="utf-8"))
    kaguya = next(c for c in result["characters"] if c["name"] == "kaguya")
    assert kaguya["candidates"] == 6 and kaguya["positives"] == 3
    assert kaguya["best"]["found"] == 3 and kaguya["best"]["wronglyIncluded"] == 0
    assert result["overall"]["sweep"] and "found" in result["overall"]["best"]
    assert "wrongly included" in summary and "TEST STAND-IN" in summary
    assert text_path.read_text(encoding="utf-8") == summary


def result_detection(json_path):
    detection = json.loads(json_path.read_text(encoding="utf-8"))["detection"]
    return detection["clips"], detection["clipsWithCharacter"]


def _user_style_set(root, videos):
    """The user's real layout: the given folder IS the set; numbered clips,
    no ref files, empty label folders, a half-written export."""
    set_dir = root / "Test clips"
    (set_dir / "kaguya").mkdir(parents=True)
    (set_dir / "miyuki").mkdir()
    (set_dir / "none").mkdir()
    for number in (1, 2, 10, 3):
        shutil.copyfile(videos["red"], set_dir / "kaguya" / f"{number}.mp4")
    (set_dir / "kaguya" / ".11.mp4.part").write_bytes(b"half written")
    (set_dir / "kaguya" / "12.mp4.part").write_bytes(b"half written")
    return set_dir


def test_user_layout_natural_order_and_in_progress_files(videos, tmp_path):
    set_dir = _user_style_set(tmp_path, videos)
    assert evaluate.find_sets(set_dir) == [set_dir]
    files, characters, notes = evaluate.read_set(set_dir)
    assert [f["path"].name for f in files] == ["1.mp4", "2.mp4", "3.mp4", "10.mp4"]
    assert list(characters) == ["kaguya"]
    assert characters["kaguya"]["references"][0]["name"] == "kaguya/1.mp4"
    assert any("miyuki has no clips yet" in note for note in notes)
    assert "miyuki" not in characters
    assert any("still being written" in note for note in notes)


def test_references_can_be_chosen_on_the_command_line(videos, tmp_path):
    set_dir = _user_style_set(tmp_path, videos)
    chosen = evaluate.parse_ref_args(["kaguya=3.mp4,10.mp4"])
    _files, characters, _notes = evaluate.read_set(set_dir, chosen)
    assert [f["path"].name for f in characters["kaguya"]["references"]] == ["3.mp4", "10.mp4"]
    with pytest.raises(evaluate.ScoringError, match="not one of its clips"):
        evaluate.read_set(set_dir, evaluate.parse_ref_args(["kaguya=99.mp4"]))
    with pytest.raises(evaluate.ScoringError, match="character=file"):
        evaluate.parse_ref_args(["kaguya"])


def test_score_folder_never_writes_into_the_labelled_folder(videos, tmp_path, isolated_state):
    from amv_charsearch.pipeline import SearchSettings

    set_dir = _user_style_set(tmp_path, videos)
    before = sorted(str(p) for p in set_dir.rglob("*"))
    settings = SearchSettings(matcher="colour-standin", device="cpu", root=str(tmp_path / "cache"))
    with pytest.raises(evaluate.ScoringError, match="inside the labelled folder"):
        evaluate.score_folder_command(set_dir, settings, set_dir / "results", log=lambda m: None,
                                      detector_factory=lambda: FakeDetector())
    written = evaluate.score_folder_command(set_dir, settings, None, log=lambda m: None,
                                            detector_factory=lambda: FakeDetector(), refs=["kaguya=2.mp4"])
    json_path = written[0][0]
    assert json_path.parent == isolated_state / "character_search_results"
    assert result_detection(json_path) == (4, 4)
    assert sorted(str(p) for p in set_dir.rglob("*")) == before


def test_score_key_uses_overlap_and_leaves_the_reference_out(videos, tmp_path):
    from amv_charsearch.pipeline import SearchSettings

    clips = tmp_path / "clips.json"
    clips.write_text(json.dumps({"scenes": [{"index": n, "start": n * 2.0, "end": n * 2.0 + 2.0} for n in range(4)]}),
                     encoding="utf-8")
    key = tmp_path / "red.json"
    key.write_text(json.dumps({"kind": "ultimate-amv-character-answer-key", "version": 1, "character": "Red",
                               "episode": {"name": "episode.mkv"},
                               "clips": [{"start": 0.1, "end": 1.9}, {"start": 4.0, "end": 6.0}]}), encoding="utf-8")
    settings = SearchSettings(matcher="colour-standin", device="cpu", root=str(tmp_path / "cache"))
    written = evaluate.score_key_command(videos["episode"], clips, [key], settings, tmp_path / "out",
                                         log=lambda m: None, detector_factory=lambda: FakeDetector())
    result = json.loads(written[0][0].read_text(encoding="utf-8"))
    red = result["characters"][0]
    assert red["candidates"] == 3 and red["positives"] == 1
    assert red["best"]["found"] == 1 and red["best"]["wronglyIncluded"] == 0


def _record_batches(monkeypatch):
    """Record how many clips each call of the web stand-in's score() got."""
    from amv_charsearch.matchers.web_standin import WebStandInMatcher

    sizes = []
    original = WebStandInMatcher.score

    def score(self, reference, clips):
        sizes.append(len(clips))
        return original(self, reference, clips)

    monkeypatch.setattr(WebStandInMatcher, "score", score)
    return sizes


def _web_settings(tmp_path, **matcher_settings):
    from amv_charsearch.pipeline import SearchSettings

    return SearchSettings(matcher="web-standin", matcher_settings=matcher_settings, device="cpu",
                          root=str(tmp_path / "cache"))


def _set_day_count(state_dir, name, count):
    from datetime import date

    usage = Path(state_dir) / "character_search_usage"
    usage.mkdir(parents=True, exist_ok=True)
    (usage / f"{name}.json").write_text(json.dumps({date.today().isoformat(): count}), encoding="utf-8")


def test_score_folder_packs_clips_into_requests_like_a_search(videos, tmp_path, monkeypatch):
    # Review finding F1: scoring used to send a web matcher one clip per
    # request. Now unanswered clips go to the matcher together and are packed
    # by its batch size (4 for the web stand-in), exactly as a search packs them.
    sizes = _record_batches(monkeypatch)
    _labelled_set(tmp_path / "labelled", videos)
    written = evaluate.score_folder_command(tmp_path / "labelled", _web_settings(tmp_path), tmp_path / "results",
                                            log=lambda m: None, detector_factory=lambda: FakeDetector())
    json_path, _text_path, summary = written[0]
    result = json.loads(json_path.read_text(encoding="utf-8"))
    # 7 files: kaguya and chika each have 1 reference and 6 candidates -> 4 + 2 per character
    assert sizes == [4, 2, 4, 2]
    assert result["usage"]["requests"] == 4 and result["clipsPerBatch"] == 4
    assert result["counts"]["scoreBatches"] == 4 and result["counts"]["clipsSentToMatcher"] == 12
    assert "12 clips sent in 4 batches of up to 4 clips" in summary
    assert all(c["matcherUse"] == {"clipsSent": 6, "batches": 2, "fromSaved": 0} for c in result["characters"])
    # a search over 4 clips packs the same way: one call with all 4
    sizes.clear()
    code, lines = _run(_request(videos["episode"], tmp_path / "search-cache", matcher="web-standin"))
    assert code == 0 and sizes == [4] and lines[-1]["counts"]["scoreBatches"] == 1
    # a repeat answers everything from saved results and sends nothing
    sizes.clear()
    written = evaluate.score_folder_command(tmp_path / "labelled", _web_settings(tmp_path), tmp_path / "results",
                                            log=lambda m: None, detector_factory=lambda: FakeDetector())
    again = json.loads(written[0][0].read_text(encoding="utf-8"))
    assert sizes == [] and again["usage"]["requests"] == 0
    assert all(c["matcherUse"]["fromSaved"] == 6 for c in again["characters"])
    assert [c["best"] for c in again["characters"]] == [c["best"] for c in result["characters"]]


def test_unanswered_clips_are_not_checked_not_missed(videos, tmp_path):
    # Review finding F3: a clip the matcher could not answer used to count as
    # missed (or as correctly left out). failEvery=2 makes every second
    # pretend request fail, so the second batch of each character (2 clips) has
    # no answer.
    _labelled_set(tmp_path / "labelled", videos)
    written = evaluate.score_folder_command(tmp_path / "labelled", _web_settings(tmp_path, failEvery=2),
                                            tmp_path / "results", log=lambda m: None,
                                            detector_factory=lambda: FakeDetector())
    json_path, _text_path, summary = written[0]
    result = json.loads(json_path.read_text(encoding="utf-8"))
    assert result["notCheckedTotal"] == 4 and result["incomplete"] is None
    for character in result["characters"]:
        assert len(character["notChecked"]) == 2
        assert all("pretend web request failed" in item["reason"] for item in character["notChecked"])
        checked = character["candidates"] - 2
        for row in character["sweep"]:
            assert row["notChecked"] == 2
            assert row["found"] + row["missed"] + row["wronglyIncluded"] <= checked
        names = {item["name"] for item in character["notChecked"]}
        assert not names & set(character["atBest"]["missed"])
        assert set(character["atBest"]["notChecked"]) == names
    assert all(row["notChecked"] == 4 for row in result["overall"]["sweep"])
    assert summary.count("  Not checked: 2 (") == 2 and "(not checked: 4, left out of these counts)" in summary


def test_answer_key_mode_reports_not_checked_too(videos, tmp_path):
    clips = tmp_path / "clips.json"
    clips.write_text(json.dumps([{"id": n, "start": n * 2.0, "end": n * 2.0 + 2.0} for n in range(4)]), encoding="utf-8")
    key = tmp_path / "red.json"
    key.write_text(json.dumps({"kind": "ultimate-amv-character-answer-key", "version": 1, "character": "Red",
                               "clips": [{"start": 0.0, "end": 2.0}, {"start": 4.0, "end": 6.0}]}), encoding="utf-8")
    written = evaluate.score_key_command(videos["episode"], clips, [key], _web_settings(tmp_path, failEvery=1),
                                         tmp_path / "out", log=lambda m: None, detector_factory=lambda: FakeDetector())
    json_path, _text_path, summary = written[0]
    red = json.loads(json_path.read_text(encoding="utf-8"))["characters"][0]
    # 3 candidates (the reference is left out), all in one failed batch
    assert red["candidates"] == 3 and len(red["notChecked"]) == 3
    assert all(row["found"] == row["missed"] == row["wronglyIncluded"] == 0 for row in red["sweep"])
    assert "Not checked: 3 (1 should match, 2 should not)" in summary


def test_daily_limit_stops_scoring_cleanly_with_partial_results(videos, tmp_path, isolated_state):
    # Review finding F2: hitting the daily limit used to end the scoring run
    # with a traceback and no result file. The stand-in's day budget is 10,000
    # requests; leave room for 3. Characters are scored in name order, so
    # chika gets both her batches and kaguya only her first (4 of 6 clips).
    _labelled_set(tmp_path / "labelled", videos)
    _set_day_count(isolated_state, "web-standin", 9_997)
    written = evaluate.score_folder_command(tmp_path / "labelled", _web_settings(tmp_path), tmp_path / "results",
                                            log=lambda m: None, detector_factory=lambda: FakeDetector())
    json_path, text_path, summary = written[0]
    result = json.loads(json_path.read_text(encoding="utf-8"))
    assert result["incomplete"]["kind"] == "daily-limit" and "Daily limit" in result["incomplete"]["reason"]
    assert result["usage"]["requests"] == 3
    kaguya, chika = (next(c for c in result["characters"] if c["name"] == name) for name in ("kaguya", "Chika Fujiwara"))
    assert chika["notChecked"] == [] and chika["matcherUse"]["batches"] == 2
    assert [item["name"] for item in kaguya["notChecked"]] == ["kaguya+Chika Fujiwara/both.mkv", "none/ゴミ.mkv"]
    assert all("stopped early" in item["reason"] for item in kaguya["notChecked"])
    # the unchecked "both" clip should have matched, but it is not a miss
    assert kaguya["best"]["found"] == 2 and kaguya["best"]["missed"] == 0 and kaguya["best"]["notChecked"] == 2
    assert result["notCheckedTotal"] == 2
    assert summary.splitlines()[1].startswith("INCOMPLETE RUN, stopped early (daily limit)")
    assert text_path.read_text(encoding="utf-8") == summary
    # The 4 answers kaguya did get are saved; the next day the run continues
    # and sends only the 2 clips that were not checked.
    _set_day_count(isolated_state, "web-standin", 0)
    written = evaluate.score_folder_command(tmp_path / "labelled", _web_settings(tmp_path), tmp_path / "results",
                                            log=lambda m: None, detector_factory=lambda: FakeDetector())
    again = json.loads(written[0][0].read_text(encoding="utf-8"))
    assert again["incomplete"] is None and again["notCheckedTotal"] == 0 and again["usage"]["requests"] == 1


def test_scoring_command_exits_cleanly_when_the_daily_limit_is_hit(videos, tmp_path, isolated_state, monkeypatch,
                                                                    capsys):
    import charsearch_cli
    from amv_charsearch import detector as detector_mod

    monkeypatch.setattr(detector_mod, "create_detector", lambda *args, **kwargs: FakeDetector())
    _labelled_set(tmp_path / "labelled", videos)
    _set_day_count(isolated_state, "web-standin", 9_999)
    out = tmp_path / "results"
    code = charsearch_cli.main(["score-folder", str(tmp_path / "labelled"), "--matcher", "web-standin",
                                "--device", "cpu", "--out", str(out)])
    captured = capsys.readouterr()
    assert code == 3
    assert "Traceback" not in captured.out + captured.err
    assert "INCOMPLETE RUN" in captured.out and "stopped early" in captured.err
    result = json.loads((out / "set-one.web-standin.score.json").read_text(encoding="utf-8"))
    assert result["incomplete"]["kind"] == "daily-limit" and result["usage"]["requests"] == 1
    assert result["notCheckedTotal"] == 8  # chika: 4 of 6 answered; kaguya: none of 6 sent


def test_cli_lists_matchers():
    output = subprocess.run([sys.executable, "-X", "utf8", str(BACKEND / "charsearch_cli.py"), "matchers"],
                            capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)
    payload = json.loads(output.stdout.strip().splitlines()[-1])
    names = {item["name"]: item for item in payload["matchers"]}
    assert names["colour-standin"]["standIn"] is True and names["web-standin"]["usesNetwork"] is True


def test_clip_key_is_stable():
    assert cache.clip_key(1.0, 2.0) == cache.clip_key(1.0004, 2.0)
