"""Character Search's "Gemini (your key)" route: search episodes by sending
small numbered video pieces to Google's Gemini Decision 2.

The method was proven in experiments\\decision2-video (2026-12-17, Blue Box
S02E06): about 99 percent of a character's scenes found at the 0.50 cutoff.

Per episode:
1. The app's own scene detection gives the scenes (same times and padding as
   the local search, scenes.scene_windows).
2. The scenes are grouped into pieces of about 2 minutes, cut on scene
   boundaries. Each piece becomes a silent 854x480 video at 1 frame per
   second with an 80 pixel black band on top that reads "CLIP <number>".
   The caption is drawn BEFORE the fps filter: drawn after it, the pictures
   ran up to half a second ahead of the captions and wrong picks went from
   2 to 22. Software decode and libx264 only, so every PC can do it.
3. A search is a list of up to 6 questions in any mix: characters (reference
   pictures, up to 4) and typed words. One request per piece carries every
   question the piece still needs: the reference pictures, the piece and one
   yes/no question per scene and question ("Is Person A on screen while the
   caption reads CLIP 37?", 'Does "close-up of eyes" describe what is on
   screen while the caption reads CLIP 37?'). The piece is uploaded and billed
   once, whatever the number of questions.
4. Answers are saved per piece AND per question, keyed by everything that
   changes them (episode content, the piece's scenes, the video settings, the
   model; the pictures' content or the words). The same search never uploads
   or pays again, a search that adds a question asks only that one, and a
   cancelled search resumes after the last finished piece.
5. Scenes go to the page as clip lines (the same shape as the local search,
   one score per question in "characters"), so the grid, preview and export
   work unchanged. Which scenes show is decided on the page (per-question
   filters and the strictness controls).

Request: {"searchId", "episodes": [{"episodeId", "episode", "scenes", "fps"}],
          "questions": [{"kind": "character", "id", "name", "images"} | {"kind": "text", "text"}],
          "clearShots": bool, "replayOnly": bool,
          "tier": "free" | "paid", "pieceSeconds", "crf", "cacheRoot", "stateRoot"}
          (older requests with "kind", "characters" and "query" are read too)
Lines: started, progress, wait, clip, piece-error, episode-error, done |
cancelled | error | search-error (a problem every piece would hit: no key, bad
key, region, daily limit, no connection).
"""

import hashlib
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import cache, gemini_api
from .scenes import scene_windows

DEFAULT_PIECE_SECONDS = 118.0   # about 2 minutes: first results in about 20 s (see decision2-route-plan.md)
DEFAULT_CRF = 34
# Leans toward finding more: in the Blue Box test 0.30 found 108 of 110 and 167 of 167
# character clips and 11 of 11 typed "close-up of eyes" clips (0.50: 106, 166 and 10),
# for 2 to 5 more wrong picks per question. Only counts matches in the done line; the
# page's strictness controls decide what shows.
DEFAULT_CUTOFF = 0.3
WIDTH, HEIGHT, BAND = 854, 480, 80
PIECE_FPS = 1
MAX_QUESTIONS = 900              # Google allows 1,000 per request
TAIL_MERGE_SECONDS = 15.0        # a last piece shorter than this joins the one before it
MAX_CHARACTERS = 4               # Person A to D
MAX_QUESTIONS_PER_SEARCH = 6     # characters and typed questions together
MAX_PICTURES = 3                 # pictures sent per character
STILL_FLOOR = 0.05               # the slider's lowest value: scenes under it can never show
STILL_HEIGHT = 360
PROMPT_VERSION = "1"
LABELS = "ABCD"

INTRO = "Anime episode. The caption above the picture names the clip that is playing.\n"
RULES = ("Judge people by face, hair style, hair colour and eye colour; clothes, pose, lighting and distance may differ, "
         "and a view from behind counts. Other people with a similar hair colour are not the same person.\n")
CLEAR_PERSON = ("Count a person only when they are clearly visible on screen: not when only their hands, feet, a tiny "
                "far-away figure or a reflection can be seen.\n")
CLEAR_TEXT = "Answer yes only when it is clearly visible on screen, not when it is only hinted at, tiny or reflected.\n"

ASS_HEAD = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {WIDTH}
PlayResY: {HEIGHT + BAND}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: N,Arial,78,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,1,0,0,0,100,100,2,0,1,0,0,8,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


# -- light on the PC -------------------------------------------------------------
# The search runs while the user records or edits, so it never takes the whole
# processor: every ffmpeg runs below normal priority, at most TOOLS_AT_ONCE of
# them (pieces and scene pictures together), and only on half of the threads.

BELOW_NORMAL_PRIORITY = 0x0000_4000   # Windows BELOW_NORMAL_PRIORITY_CLASS
TOOLS_AT_ONCE = 2                     # one piece and one scene picture


def _own_process_mask():
    """(kernel32, this process, the threads it may run on as a bit mask)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t),
                                                ctypes.POINTER(ctypes.c_size_t)]
    kernel32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    process = kernel32.GetCurrentProcess()
    allowed, system = ctypes.c_size_t(0), ctypes.c_size_t(0)
    if not kernel32.GetProcessAffinityMask(process, ctypes.byref(allowed), ctypes.byref(system)):
        raise OSError(ctypes.get_last_error(), "GetProcessAffinityMask failed")
    return kernel32, process, allowed.value


def light_mask(mask):
    """Half of the threads in `mask`, at least one. The highest numbered ones:
    whole cores stay free, and on processors with big and small cores the free
    ones are the big ones."""
    threads = [bit for bit in range(mask.bit_length()) if mask >> bit & 1]
    return sum(1 << bit for bit in threads[-max(1, len(threads) // 2):])


def keep_job_light():
    """Keep this process, and every ffmpeg it starts from now on (they inherit
    it), on half of the threads. Called once by the job program. Best effort:
    without it the priority and the thread counts below still apply."""
    if os.name != "nt":
        return
    try:
        kernel32, process, mask = _own_process_mask()
        if mask:
            kernel32.SetProcessAffinityMask(process, light_mask(mask))
    except (OSError, AttributeError):
        pass


def decode_threads():
    """Decoder threads for one ffmpeg: half of the PC's, at most 8."""
    return max(1, min(8, (os.cpu_count() or 4) // 2))


class JobToken:
    """Set once by Cancel; kills every live ffmpeg at once (the same shape as
    pipeline.CancelToken, without pulling in the local search's libraries).
    `slots` keeps pieces and scene pictures together within TOOLS_AT_ONCE."""

    def __init__(self):
        self._event = threading.Event()
        self.processes = set()
        self.slots = threading.Semaphore(TOOLS_AT_ONCE)

    def cancel(self):
        self._event.set()
        for process in list(self.processes):
            try:
                if process.poll() is None:
                    process.kill()
            except OSError:
                pass

    def cancelled(self):
        return self._event.is_set()


class Stopped(Exception):
    """Another piece hit a problem that stops the whole search."""


# -- pieces ----------------------------------------------------------------------

def plan_pieces(windows, seconds=DEFAULT_PIECE_SECONDS, questions_per_scene=1):
    """Scenes (scene_windows) -> pieces: lists of consecutive scenes about
    `seconds` long (raw times), never more than MAX_QUESTIONS questions."""
    seconds = max(10.0, float(seconds))
    per_scene = max(1, int(questions_per_scene))
    pieces, current = [], []
    for window in windows:
        current.append(window)
        long_enough = current[-1]["sourceEnd"] - current[0]["sourceStart"] >= seconds
        full = (len(current) + 1) * per_scene > MAX_QUESTIONS
        if long_enough or full:
            pieces.append(current)
            current = []
    if current:
        last = pieces[-1] if pieces else None
        short = current[-1]["sourceEnd"] - current[0]["sourceStart"] < TAIL_MERGE_SECONDS
        if last is not None and short and (len(last) + len(current)) * per_scene <= MAX_QUESTIONS:
            last.extend(current)
        else:
            pieces.append(current)
    return pieces


def scene_number(window):
    return int(window["index"]) + 1


def ass_time(seconds):
    centi = max(0, round(float(seconds) * 100))
    return f"{centi // 360000}:{centi // 6000 % 60:02d}:{centi // 100 % 60:02d}.{centi % 100:02d}"


def captions(piece):
    """The ASS file text: "CLIP <n>" over each scene's raw time inside the piece."""
    start = piece[0]["sourceStart"]
    lines = [f"Dialogue: 0,{ass_time(w['sourceStart'] - start)},{ass_time(w['sourceEnd'] - start)},N,,0,0,0,,CLIP {scene_number(w)}"
             for w in piece]
    return ASS_HEAD + "\n".join(lines) + "\n"


def piece_filter(ass_name):
    """Letterboxed to 854x480 (4:3 episodes are not stretched), the band on
    top, the caption, THEN one frame per second."""
    return (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2,setsar=1,"
            f"pad={WIDTH}:{HEIGHT + BAND}:({WIDTH}-iw)/2:{BAND}+({HEIGHT}-ih)/2:black,format=yuv420p,"
            f"subtitles={ass_name},fps={PIECE_FPS}")


def piece_command(ffmpeg, episode, piece, ass_name, out_name, crf=DEFAULT_CRF):
    """ffmpeg arguments for one piece. Run with cwd = the piece folder: the
    caption file is named without a path, because a Windows path inside the
    subtitles filter breaks on its colon."""
    start = piece[0]["sourceStart"]
    length = piece[-1]["sourceEnd"] - start
    return [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", "-threads", str(decode_threads()),
            "-ss", f"{start:.4f}", "-i", str(episode), "-t", f"{length:.4f}",
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", piece_filter(ass_name),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(int(crf)), "-movflags", "+faststart", out_name]


def still_command(ffmpeg, episode, at, out_path):
    return [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", "-threads", str(min(4, decode_threads())),
            "-ss", f"{max(0.0, at):.4f}", "-i", str(episode),
            "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale=-2:{STILL_HEIGHT}", "-q:v", "4", str(out_path)]


def child_env():
    """The environment for ffmpeg: never the key."""
    return {name: value for name, value in os.environ.items()
            if name not in (gemini_api.KEY_ENV, "GEMINI_API_KEY", "GOOGLE_API_KEY")}


def run_tool(command, token, cwd=None, timeout=900.0, halted=None):
    """Run ffmpeg below normal priority, in one of the job's slots; returns
    stderr text on failure, None on success. Raises gemini_api.Cancelled on
    cancel, and when `halted` says the search is stopping; both are looked at
    while it waits for a slot too."""
    stopping = halted or token.cancelled
    while not token.slots.acquire(timeout=0.05):
        if stopping():
            raise gemini_api.Cancelled()
    try:
        if stopping():
            raise gemini_api.Cancelled()
        return _run_tool(command, token, cwd, timeout, stopping)
    finally:
        token.slots.release()


def _run_tool(command, token, cwd, timeout, stopping):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | (BELOW_NORMAL_PRIORITY if os.name == "nt" else 0)
    process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, env=child_env(), creationflags=flags)
    try:
        from clip_cli import _tie_to_this_process

        _tie_to_this_process(process)
    except Exception:  # noqa: BLE001 - best effort: the app's job object also kills it
        pass
    token.processes.add(process)
    tail = []

    def drain():
        for raw in process.stderr:
            tail.append(raw.decode("utf-8", "replace"))
            del tail[:-40]

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    started = time.monotonic()
    try:
        while process.poll() is None:
            if stopping():
                process.kill()
                raise gemini_api.Cancelled()
            if time.monotonic() - started > timeout:
                process.kill()
                return "The video tool stopped responding."
            time.sleep(0.05)
    finally:
        token.processes.discard(process)
        reader.join(2)
    if stopping():
        raise gemini_api.Cancelled()
    return None if process.returncode == 0 else ("".join(tail).strip() or f"exit code {process.returncode}")


# -- questions -------------------------------------------------------------------

def clean_query(text):
    return " ".join(str(text or "").replace('"', "'").split())[:200]


def question_list(request):
    """The request's questions, in the search's order: {"kind": "character",
    "id", "name", "images"} or {"kind": "text", "text"}. Requests from before
    mixed searches (one "kind" with "characters" or "query") are read too."""
    raw = request.get("questions")
    if raw is None:
        if request.get("kind") == "text":
            raw = [{"kind": "text", "text": request.get("query")}]
        else:
            raw = [{**dict(c or {}), "kind": "character"} for c in request.get("characters") or []]
    return list(raw or [])


def question_key(kind, what, clear):
    """Everything about one question that changes its answers (the episode,
    the piece and the video settings are in the piece key)."""
    payload = json.dumps({"model": gemini_api.MODEL, "prompt": PROMPT_VERSION, "kind": kind, "clear": bool(clear),
                          **what}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def prepare_questions(raw, clear):
    """The questions as the job needs them: a character's pictures (the first
    MAX_PICTURES, their bytes and content hash) or the cleaned words, each with
    the key its saved answers go under. The same question twice is asked once."""
    questions = []
    for number, item in enumerate(raw):
        item = dict(item or {})
        if item.get("kind") == "text":
            text = clean_query(item.get("text"))
            if not text:
                raise ValueError(f"Question {number + 1} has no words.")
            question = {"kind": "text", "text": text, "name": text}
            what = {"text": text}
        else:
            pictures = []
            for path in list(item.get("images") or [])[:MAX_PICTURES]:
                data = Path(path).read_bytes()
                pictures.append({"path": str(path), "data": data, "hash": hashlib.sha256(data).hexdigest(),
                                 "mime": gemini_api.image_mime(path)})
            if not pictures:
                raise ValueError(f"Question {number + 1} has no picture.")
            question = {"kind": "character", "id": str(item.get("id") or ""), "pictures": pictures,
                        "name": str(item.get("name") or "").strip() or f"Character {number + 1}"}
            what = {"pictures": [p["hash"] for p in pictures]}
        question["key"] = question_key(question["kind"], what, clear)
        questions.append(question)
    if not 1 <= len(questions) <= MAX_QUESTIONS_PER_SEARCH:
        raise ValueError(f"A Gemini search takes 1 to {MAX_QUESTIONS_PER_SEARCH} questions.")
    if len({q["key"] for q in questions if q["kind"] == "character"}) > MAX_CHARACTERS:
        raise ValueError(f"A Gemini search takes up to {MAX_CHARACTERS} characters.")
    return questions


def unique_questions(questions):
    seen, unique = set(), []
    for question in questions:
        if question["key"] not in seen:
            seen.add(question["key"])
            unique.append(question)
    return unique


def ask_plan(asked):
    """One request's questions with their id prefix and label: characters are
    Person A, B... in the order asked (p0, p1...), typed questions t0, t1..."""
    plan, people, texts = [], 0, 0
    for question in unique_questions(asked):
        if question["kind"] == "character":
            plan.append((question, f"p{people}", f"Person {LABELS[people]}"))
            people += 1
        else:
            plan.append((question, f"t{texts}", None))
            texts += 1
    return plan


def build_questions(piece, plan):
    """Every question of the request for every scene of the piece."""
    questions = {}
    for scene in piece:
        n = scene_number(scene)
        for question, prefix, label in plan:
            if question["kind"] == "character":
                text = f"Is {label} on screen while the caption reads CLIP {n}?"
            else:
                text = f'Does "{question["text"]}" describe what is on screen while the caption reads CLIP {n}?'
            questions[f"{prefix}_{n}"] = {"type": "noul", "instructions": text}
    return questions


def build_parts(video, plan, clear=False):
    """The reference pictures of the characters asked, the intro, the piece,
    then the rules (the people rules only when a character is asked)."""
    parts = []
    people = [(question, label) for question, _prefix, label in plan if question["kind"] == "character"]
    for question, label in people:
        plural = "s" if len(question["pictures"]) > 1 else ""
        parts.append(gemini_api.text_part(f"Reference photo{plural} of {label}:\n"))
        parts += [gemini_api.image_part(p["data"], p["mime"]) for p in question["pictures"]]
    parts.append(gemini_api.text_part(INTRO))
    parts.append(gemini_api.video_part(video, fps=PIECE_FPS))
    rules = RULES + (CLEAR_PERSON if clear else "") if people else ""
    if clear and any(question["kind"] == "text" for question, _prefix, _label in plan):
        rules += CLEAR_TEXT
    if rules:
        parts.append(gemini_api.text_part(rules))
    return parts


def video_settings_for(crf):
    """What a piece looks like. Part of every saved answer's name: never add
    how it was made (which decoder, how many threads), or every answer already
    saved is asked and paid for again."""
    return {"width": WIDTH, "height": HEIGHT, "band": BAND, "fps": PIECE_FPS, "crf": crf,
            "detail": "low", "codec": "libx264"}


def piece_key(fingerprint, piece, video_settings):
    """The piece as Google sees it: the episode's content, the scenes and the
    video settings. Its answers are saved per question under it."""
    payload = json.dumps({
        "model": gemini_api.MODEL, "prompt": PROMPT_VERSION, "episode": fingerprint,
        "scenes": [[w["index"], w["sourceStart"], w["sourceEnd"]] for w in piece],
        "video": video_settings,
    }, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


# -- answers ---------------------------------------------------------------------

def normalise_answers(raw):
    """{question id: probability} from the API's answers; unreadable answers left out."""
    answers = {}
    for qid, answer in (raw or {}).items():
        try:
            answers[str(qid)] = round(gemini_api.read_probability(answer), 6)
        except ValueError:
            continue
    return answers


def split_answers(piece, plan, answers):
    """{question key: {scene number (text): probability}} from one request's
    answers. A scene without a readable answer is left out (asked again next
    time)."""
    by_question = {}
    for question, prefix, _label in plan:
        scenes = {}
        for scene in piece:
            n = scene_number(scene)
            value = answers.get(f"{prefix}_{n}")
            if value is not None:
                scenes[str(n)] = value
        by_question[question["key"]] = scenes
    return by_question


def is_complete(piece, scenes):
    """True when a question has an answer for every scene of the piece."""
    return scenes is not None and all(str(scene_number(scene)) in scenes for scene in piece)


def scene_results(piece, questions, by_question):
    """[(scene window, [score per question])] for one piece, in the search's
    question order; None where a question has no answer for the scene yet."""
    results = []
    for scene in piece:
        n = str(scene_number(scene))
        results.append((scene, [(by_question.get(question["key"]) or {}).get(n) for question in questions]))
    return results


class AnswerStore:
    """Saved answers, one file per piece and question:
    <root>\\answers\\<episode fingerprint>\\<piece key>\\<question key>.json
    holding {scene number: probability}. A search that adds a question finds
    the others' answers here and asks only the new one."""

    def __init__(self, root):
        self.root = Path(root)

    def path(self, fingerprint, piece, question):
        return self.root / "answers" / fingerprint / piece / f"{question}.json"

    def load(self, fingerprint, piece, question):
        saved = cache.read_json(self.path(fingerprint, piece, question))
        if isinstance(saved, dict) and saved.get("version") == 2 and isinstance(saved.get("answers"), dict):
            return {str(n): float(v) for n, v in saved["answers"].items() if isinstance(v, (int, float))}
        return None

    def save(self, fingerprint, piece, question, answers, tokens):
        cache.atomic_write_json(self.path(fingerprint, piece, question), {
            "version": 2, "model": gemini_api.MODEL, "answers": answers, "tokens": int(tokens),
            "savedAt": round(time.time(), 1),
        }, durable=True)


# -- the job ---------------------------------------------------------------------

def default_root():
    from amv_audio.config import STATE_DIR

    return Path(STATE_DIR) / "character_search_gemini"


class _Episode:
    def __init__(self, item):
        self.id = item.get("episodeId")
        self.path = item.get("episode")
        self.fps = item.get("fps")
        self.windows = scene_windows(item.get("scenes") or [], self.fps)
        for window in self.windows:
            window["fps"] = self.fps
        self.fingerprint = None
        self.pieces = []
        self.done = 0
        self.total = len(self.windows)


def run_gemini_search(request, emit, token=None, post=None, sleep=time.sleep, clock=time.monotonic,
                      wall=time.time, ffmpeg=None, environ=None):
    """Returns the exit code: 0 done, 1 error, 2 cancelled."""
    started = clock()
    token = token or JobToken()
    search_id = request.get("searchId") if isinstance(request, dict) else None
    counts = {"scored": 0, "matches": 0, "pieces": 0, "replayed": 0, "failed": 0, "unanswered": 0}
    counts_lock = threading.Lock()
    stop = {"error": None}
    work = None

    def elapsed():
        return round(clock() - started, 2)

    try:
        if not isinstance(request, dict):
            raise ValueError("The search request must be a JSON object.")
        clear = bool(request.get("clearShots"))
        questions = prepare_questions(question_list(request), clear)
        replay_only = bool(request.get("replayOnly"))
        tier = "paid" if request.get("tier") == "paid" else "free"
        seconds = float(request.get("pieceSeconds") or DEFAULT_PIECE_SECONDS)
        crf = int(request.get("crf") or DEFAULT_CRF)
        root = Path(request.get("stateRoot") or default_root())
        scans_root = Path(request.get("cacheRoot") or cache.default_root())
        store = AnswerStore(root)
        video_settings = video_settings_for(crf)
        key = gemini_api.read_api_key(environ)

        episodes = []
        for item in list(request.get("episodes") or []):
            episode = _Episode(item)
            try:
                if not episode.path or not Path(episode.path).is_file():
                    raise FileNotFoundError("The episode file is missing. Was it moved or renamed?")
                if not episode.windows:
                    raise ValueError("The episode has no scenes.")
                episode.fingerprint = cache.content_fingerprint(episode.path)
            except (OSError, ValueError) as error:
                emit({"type": "episode-error", "searchId": search_id, "episodeId": episode.id, "message": str(error)})
                continue
            # Planned for the most questions a search can hold, so the pieces (and
            # their saved answers) stay the same when questions are added.
            episode.pieces = plan_pieces(episode.windows, seconds, MAX_QUESTIONS_PER_SEARCH)
            episodes.append(episode)
        total_pieces = sum(len(e.pieces) for e in episodes)
        emit({"type": "started", "searchId": search_id, "route": "gemini", "episodeCount": len(episodes),
              "pieceCount": total_pieces, "pieceSeconds": seconds, "defaultThreshold": DEFAULT_CUTOFF,
              "questions": len(questions), "replayOnly": replay_only,
              "waitingEpisodes": int(request.get("waitingEpisodes") or 0)})

        tool = ffmpeg
        stills_lock = threading.Lock()

        def find_ffmpeg():
            nonlocal tool
            if tool is None:
                from .frames import find_tool

                tool = find_tool("ffmpeg")
            return tool

        def still_for(episode, scene):
            """The scene's still (made once, kept with the episode's saved scan)."""
            folder = scans_root / episode.fingerprint / "gemini-stills"
            out = folder / f"{cache.clip_key(scene['start'], scene['end'])}.jpg"
            if cache.is_complete_jpeg(out):
                return str(out)
            folder.mkdir(parents=True, exist_ok=True)
            temp = out.with_name(f"{out.stem}.{os.getpid()}.{threading.get_ident()}.part.jpg")
            middle = (scene["start"] + scene["end"]) / 2
            problem = run_tool(still_command(find_ffmpeg(), episode.path, middle, temp), token, timeout=120)
            if problem or not cache.is_complete_jpeg(temp):
                cache.remove_file(temp)
                return ""
            with stills_lock:
                os.replace(temp, out)
            return str(out)

        def report(episode, index, by_question, cached, final=True):
            """Clip lines for one piece: one score per question, in the search's
            order ("characters" holds them, the line shape of the local search;
            null where a question has no answer yet). Then, once the piece is
            final, the episode's progress."""
            piece = episode.pieces[index]
            for scene, scores in scene_results(piece, questions, by_question):
                answered = [score for score in scores if score is not None]
                if final and len(answered) < len(scores):
                    with counts_lock:
                        counts["unanswered"] += 1
                if not answered:
                    continue
                best = max(answered)
                still = still_for(episode, scene) if best >= STILL_FLOOR else ""
                emit({"type": "clip", "searchId": search_id, "episodeId": episode.id, "clipId": scene["id"],
                      "sceneIndex": scene["index"], "start": scene["start"], "end": scene["end"],
                      "sourceStart": scene["sourceStart"], "sourceEnd": scene["sourceEnd"], "fps": scene.get("fps"),
                      "score": round(best, 6),
                      "characters": [{"score": None if s is None else round(s, 6)} for s in scores],
                      "status": "scored", "still": still, "stills": [], "cached": cached,
                      "detail": {"route": "gemini", "piece": index + 1}})
                if final:
                    with counts_lock:
                        counts["scored"] += 1
                        if best >= DEFAULT_CUTOFF:
                            counts["matches"] += 1
            if not final:
                return
            with counts_lock:
                episode.done += len(piece)
                counts["pieces"] += 1
                done, total = episode.done, episode.total
                pieces_done = counts["pieces"]
            emit({"type": "progress", "searchId": search_id, "episodeId": episode.id, "stage": "gemini",
                  "done": min(done, total), "total": total, "percent": round(100.0 * min(done, total) / total, 1),
                  "piecesDone": pieces_done, "pieces": total_pieces, "elapsedSeconds": elapsed()})

        # 1. Saved answers, per piece and question: shown at once, nothing
        # sent. A piece missing only some questions shows what it has now and
        # asks for the rest below. Stills a cleared cache lost are made again.
        todo, replays, partial = [], [], []
        for episode in episodes:
            for index, piece in enumerate(episode.pieces):
                saved_key = piece_key(episode.fingerprint, piece, video_settings)
                saved = {}
                for question in unique_questions(questions):
                    answers = store.load(episode.fingerprint, saved_key, question["key"])
                    if answers is not None:
                        saved[question["key"]] = answers
                missing = [q for q in unique_questions(questions) if not is_complete(piece, saved.get(q["key"]))]
                if not missing:
                    replays.append((episode, index, saved, True))
                elif replay_only:
                    replays.append((episode, index, saved, False))
                else:
                    todo.append((episode, index, saved_key, saved, missing))
                    if saved:
                        partial.append((episode, index, saved))
        if replays or partial:
            def replay(item, final):
                if token.cancelled():
                    raise gemini_api.Cancelled()
                report(item[0], item[1], item[2], True, final)

            jobs = [(item, True) for item in replays] + [(item, False) for item in partial]
            with ThreadPoolExecutor(max_workers=3) as pool:
                for future in [pool.submit(replay, item, final) for item, final in jobs]:
                    future.result()
            counts["replayed"] = sum(1 for item in replays if item[3])

        # 2. The rest: build, ask, save, show. Building runs a few pieces ahead
        # of the answers; the token window sets the pace.
        client = None
        if todo:
            if not key:
                raise gemini_api.DecisionError("no-key", gemini_api.MESSAGES["no-key"])
            find_ffmpeg()
            work = root / "work" / f"{os.getpid()}-{int(wall())}"
            work.mkdir(parents=True, exist_ok=True)
            last_wait = {"reason": None, "at": 0.0}
            wait_lock = threading.Lock()

            def on_wait(reason, wait_seconds):
                now = clock()
                with wait_lock:
                    if last_wait["reason"] == reason and now - last_wait["at"] < 2.0:
                        return
                    last_wait.update(reason=reason, at=now)
                emit({"type": "wait", "searchId": search_id, "reason": reason, "seconds": round(wait_seconds, 1)})

            def halted():
                return token.cancelled() or stop["error"] is not None

            def halt(error):
                """A problem every piece would hit: stop the others now (a
                piece being built sees it through `halted`). Scene pictures of
                pieces already answered are still finished."""
                with counts_lock:
                    if not isinstance(stop["error"], gemini_api.DecisionError):
                        stop["error"] = error

            window = gemini_api.TokenWindow(gemini_api.TOKEN_BUDGET[tier], root / "minute-window.json", clock=wall)
            client = gemini_api.DecisionClient(key, window, cancelled=halted, post=post, sleep=sleep,
                                               clock=clock, on_wait=on_wait)
            builders = threading.Semaphore(1)   # one piece at a time: ffmpeg spreads it over the job's threads itself
            senders = 6 if tier == "paid" else 4

            def one_piece(task):
                try:
                    return piece_job(task)
                except gemini_api.DecisionError as error:
                    if error.fatal:
                        halt(error)
                    raise

            def piece_job(task):
                episode, index, saved_key, saved, missing = task
                piece = episode.pieces[index]
                if token.cancelled():
                    raise gemini_api.Cancelled()
                if stop["error"] is not None:
                    raise Stopped()
                folder = work / f"{episode.fingerprint[:12]}-{index:03d}"
                folder.mkdir(parents=True, exist_ok=True)
                try:
                    with builders:
                        if stop["error"] is not None:
                            raise Stopped()
                        (folder / "clips.ass").write_text(captions(piece), encoding="utf-8")
                        problem = run_tool(piece_command(find_ffmpeg(), episode.path, piece, "clips.ass", "piece.mp4", crf),
                                           token, cwd=str(folder), halted=halted)
                    if problem:
                        emit({"type": "log", "message": f"Piece {index + 1} of {episode.path}: {problem[-600:]}"})
                        raise gemini_api.DecisionError("refused", "This part of the episode could not be read.")
                    video = (folder / "piece.mp4").read_bytes()
                    if stop["error"] is not None:
                        raise Stopped()
                    length = piece[-1]["sourceEnd"] - piece[0]["sourceStart"]
                    # One request for every question this piece still needs: the
                    # piece is uploaded and billed once, whatever their number.
                    plan = ask_plan(missing)
                    asked = build_questions(piece, plan)
                    stills = sum(len(q["pictures"]) for q, _prefix, _label in plan if q["kind"] == "character")
                    planned = gemini_api.planned_tokens(length, stills, len(asked), PIECE_FPS)
                    data = client.ask(build_parts(video, plan, clear), asked, planned)
                    fresh = split_answers(piece, plan, normalise_answers(data.get("answers")))
                    if not any(fresh.values()):
                        raise gemini_api.DecisionError("answer", gemini_api.MESSAGES["answer"])
                    share = gemini_api.used_tokens(data, planned) / len(plan)
                    by_question = dict(saved)
                    for asked_key, scenes in fresh.items():
                        if not scenes:
                            continue
                        by_question[asked_key] = {**(saved.get(asked_key) or {}), **scenes}
                        store.save(episode.fingerprint, saved_key, asked_key, by_question[asked_key], share)
                finally:
                    shutil.rmtree(folder, ignore_errors=True)
                report(episode, index, by_question, False)

            with ThreadPoolExecutor(max_workers=senders) as pool:
                futures = [(task, pool.submit(one_piece, task)) for task in todo]
                for (episode, index, *_rest), future in futures:
                    try:
                        future.result()
                    except Stopped:
                        continue
                    except gemini_api.Cancelled:
                        with counts_lock:
                            if stop["error"] is None:
                                stop["error"] = "cancelled"
                        continue
                    except gemini_api.DecisionError as error:
                        if error.fatal or stop["error"] is not None:
                            continue  # the search is stopping (reported once, below)
                        piece = episode.pieces[index]
                        with counts_lock:
                            counts["failed"] += 1
                            counts["unanswered"] += len(piece)
                        if error.detail:
                            emit({"type": "log", "message": f"Piece {index + 1} failed: {error.detail}"})
                        emit({"type": "piece-error", "searchId": search_id, "episodeId": episode.id, "piece": index + 1,
                              "from": piece[0]["sourceStart"], "to": piece[-1]["sourceEnd"], "kind": error.kind,
                              "message": error.args[0] if error.args else gemini_api.MESSAGES["refused"]})
                    except Exception as error:  # noqa: BLE001 - one broken piece never ends the batch
                        if stop["error"] is not None:
                            continue
                        piece = episode.pieces[index]
                        with counts_lock:
                            counts["failed"] += 1
                            counts["unanswered"] += len(piece)
                        emit({"type": "piece-error", "searchId": search_id, "episodeId": episode.id, "piece": index + 1,
                              "from": piece[0]["sourceStart"], "to": piece[-1]["sourceEnd"], "kind": "refused",
                              "message": f"This part could not be checked: {gemini_api.scrub(error, key)}"})
            if token.cancelled() or stop["error"] == "cancelled":
                raise gemini_api.Cancelled()
            if isinstance(stop["error"], gemini_api.DecisionError):
                raise stop["error"]

        emit({"type": "done", "searchId": search_id, "route": "gemini", "scored": counts["scored"],
              "matchesAtDefault": counts["matches"], "questions": len(questions),
              "pieces": total_pieces, "replayedPieces": counts["replayed"],
              "failedPieces": counts["failed"], "unanswered": counts["unanswered"],
              "requests": client.requests if client else 0, "tokens": client.tokens if client else 0,
              "elapsedSeconds": elapsed()})
        return 0
    except gemini_api.Cancelled:
        token.cancel()
        emit({"type": "cancelled", "searchId": search_id, "scoredSoFar": counts["scored"], "elapsedSeconds": elapsed()})
        return 2
    except gemini_api.DecisionError as error:
        emit({"type": "search-error", "searchId": search_id, "code": error.kind,
              "message": error.args[0] if error.args else gemini_api.MESSAGES.get(error.kind, "The search failed."),
              "scoredSoFar": counts["scored"]})
        if error.detail:
            emit({"type": "log", "message": f"Gemini search stopped: {error.detail}"})
        return 1
    except Exception as error:  # noqa: BLE001 - reported to the page as one error line
        emit({"type": "error", "searchId": search_id, "message": f"{error}" or type(error).__name__})
        return 1
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


def run_key_check(emit, post=None, environ=None):
    ok, kind, message = gemini_api.check_key(gemini_api.read_api_key(environ), post=post)
    emit({"type": "key-check", "ok": ok, "code": kind, "message": message})
    return 0 if ok else 1
