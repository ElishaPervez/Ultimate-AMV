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
3. One request per piece: the reference picture(s), the piece and one yes/no
   question per scene ("Is Person A on screen while the caption reads CLIP
   37?", or for words: 'Does "close-up of eyes" describe what is on screen
   while the caption reads CLIP 37?').
4. Each answer is saved, keyed by everything that changes it (episode
   content, the piece's scenes, the pictures' content or the words, the video
   settings, the model). The same search on the same episode never uploads or
   pays again, and a cancelled search resumes after the last finished piece.
5. Scenes go to the page as clip lines (the same shape as the local search),
   so the grid, preview and export work unchanged. Whether a scene counts is
   decided on the page (the strictness slider is the cutoff).

Request: {"searchId", "episodes": [{"episodeId", "episode", "scenes", "fps"}],
          "kind": "photo" | "text", "characters": [{"id", "role", "images"}],
          "query": "...", "clearShots": bool, "replayOnly": bool,
          "tier": "free" | "paid", "pieceSeconds", "crf", "cacheRoot", "stateRoot"}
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
DEFAULT_CUTOFF = 0.5
WIDTH, HEIGHT, BAND = 854, 480, 80
PIECE_FPS = 1
MAX_QUESTIONS = 900              # Google allows 1,000 per request
TAIL_MERGE_SECONDS = 15.0        # a last piece shorter than this joins the one before it
MAX_CHARACTERS = 4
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


class JobToken:
    """Set once by Cancel; kills every live ffmpeg at once (the same shape as
    pipeline.CancelToken, without pulling in the local search's libraries)."""

    def __init__(self):
        self._event = threading.Event()
        self.processes = set()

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
    return [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y",
            "-ss", f"{start:.4f}", "-i", str(episode), "-t", f"{length:.4f}",
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", piece_filter(ass_name),
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(int(crf)), "-movflags", "+faststart", out_name]


def still_command(ffmpeg, episode, at, out_path):
    return [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", "-ss", f"{max(0.0, at):.4f}", "-i", str(episode),
            "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale=-2:{STILL_HEIGHT}", "-q:v", "4", str(out_path)]


def child_env():
    """The environment for ffmpeg: never the key."""
    return {name: value for name, value in os.environ.items()
            if name not in (gemini_api.KEY_ENV, "GEMINI_API_KEY", "GOOGLE_API_KEY")}


def run_tool(command, token, cwd=None, timeout=900.0):
    """Run ffmpeg; returns stderr text on failure, None on success. Raises
    gemini_api.Cancelled on cancel."""
    process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, env=child_env(),
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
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
            if token.cancelled():
                process.kill()
                raise gemini_api.Cancelled()
            if time.monotonic() - started > timeout:
                process.kill()
                return "The video tool stopped responding."
            time.sleep(0.05)
    finally:
        token.processes.discard(process)
        reader.join(2)
    if token.cancelled():
        raise gemini_api.Cancelled()
    return None if process.returncode == 0 else ("".join(tail).strip() or f"exit code {process.returncode}")


# -- questions -------------------------------------------------------------------

def clean_query(text):
    return " ".join(str(text or "").replace('"', "'").split())[:200]


def people_spec(characters):
    """The characters of a photo search, as the request needs them: the
    pictures' bytes (the first MAX_PICTURES of each) and their content hash."""
    people = []
    for number, character in enumerate(characters[:MAX_CHARACTERS]):
        pictures = []
        for path in list(character.get("images") or [])[:MAX_PICTURES]:
            data = Path(path).read_bytes()
            pictures.append({"path": str(path), "data": data, "hash": hashlib.sha256(data).hexdigest(),
                             "mime": gemini_api.image_mime(path)})
        if not pictures:
            raise ValueError(f"Character {number + 1} has no picture.")
        people.append({"id": str(character.get("id") or ""), "role": character.get("role") or "include",
                       "label": f"Person {LABELS[number]}", "pictures": pictures})
    return people


def question_ids(kind, scene, count):
    n = scene_number(scene)
    if kind == "text":
        return [f"q_{n}"]
    return [f"p{number}_{n}" for number in range(count)]


def build_questions(kind, piece, people=None, query=""):
    questions = {}
    for scene in piece:
        n = scene_number(scene)
        if kind == "text":
            questions[f"q_{n}"] = {"type": "noul",
                                   "instructions": f'Does "{query}" describe what is on screen while the caption reads CLIP {n}?'}
            continue
        for number, person in enumerate(people):
            questions[f"p{number}_{n}"] = {"type": "noul",
                                           "instructions": f"Is {person['label']} on screen while the caption reads CLIP {n}?"}
    return questions


def build_parts(kind, video, people=None, clear=False):
    parts = []
    if kind == "photo":
        for person in people:
            plural = "s" if len(person["pictures"]) > 1 else ""
            parts.append(gemini_api.text_part(f"Reference photo{plural} of {person['label']}:\n"))
            parts += [gemini_api.image_part(p["data"], p["mime"]) for p in person["pictures"]]
    parts.append(gemini_api.text_part(INTRO))
    parts.append(gemini_api.video_part(video, fps=PIECE_FPS))
    if kind == "photo":
        parts.append(gemini_api.text_part(RULES + (CLEAR_PERSON if clear else "")))
    elif clear:
        parts.append(gemini_api.text_part(CLEAR_TEXT))
    return parts


def search_spec(kind, people, query, clear):
    """Everything about the questions that changes the answers."""
    if kind == "text":
        return {"kind": "text", "query": query, "clear": bool(clear)}
    return {"kind": "photo", "people": [[p["hash"] for p in person["pictures"]] for person in people],
            "clear": bool(clear)}


def piece_key(fingerprint, piece, spec, video_settings):
    payload = json.dumps({
        "model": gemini_api.MODEL, "prompt": PROMPT_VERSION, "episode": fingerprint,
        "scenes": [[w["index"], w["sourceStart"], w["sourceEnd"]] for w in piece],
        "search": spec, "video": video_settings,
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


def scene_results(kind, piece, answers, roles):
    """[(scene window, [score per character] or None)] for one piece. A scene
    missing any answer gets None (not judged; asked again next time)."""
    count = 1 if kind == "text" else len(roles)
    results = []
    for scene in piece:
        scores = [answers.get(qid) for qid in question_ids(kind, scene, count)]
        results.append((scene, None if any(score is None for score in scores) else scores))
    return results


def best_included(scores, roles):
    included = [score for score, role in zip(scores, roles) if role != "exclude"]
    return max(included) if included else 0.0


class AnswerStore:
    """Saved answers: <root>\\answers\\<episode fingerprint>\\<piece key>.json."""

    def __init__(self, root):
        self.root = Path(root)

    def path(self, fingerprint, key):
        return self.root / "answers" / fingerprint / f"{key}.json"

    def load(self, fingerprint, key):
        saved = cache.read_json(self.path(fingerprint, key))
        if isinstance(saved, dict) and isinstance(saved.get("answers"), dict):
            return saved
        return None

    def save(self, fingerprint, key, answers, tokens):
        cache.atomic_write_json(self.path(fingerprint, key), {
            "version": 1, "model": gemini_api.MODEL, "answers": answers, "tokens": int(tokens),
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
        kind = "text" if request.get("kind") == "text" else "photo"
        query = clean_query(request.get("query")) if kind == "text" else ""
        if kind == "text" and not query:
            raise ValueError("Type what to look for first.")
        characters = list(request.get("characters") or []) if kind == "photo" else []
        if kind == "photo" and not 1 <= len(characters) <= MAX_CHARACTERS:
            raise ValueError(f"A Gemini photo search takes 1 to {MAX_CHARACTERS} characters.")
        people = people_spec(characters) if kind == "photo" else []
        roles = [person["role"] for person in people] if kind == "photo" else ["include"]
        clear = bool(request.get("clearShots"))
        replay_only = bool(request.get("replayOnly"))
        tier = "paid" if request.get("tier") == "paid" else "free"
        seconds = float(request.get("pieceSeconds") or DEFAULT_PIECE_SECONDS)
        crf = int(request.get("crf") or DEFAULT_CRF)
        root = Path(request.get("stateRoot") or default_root())
        scans_root = Path(request.get("cacheRoot") or cache.default_root())
        store = AnswerStore(root)
        spec = search_spec(kind, people, query, clear)
        video_settings = {"width": WIDTH, "height": HEIGHT, "band": BAND, "fps": PIECE_FPS, "crf": crf,
                          "detail": "low", "codec": "libx264"}
        key = gemini_api.read_api_key(environ)
        per_scene = 1 if kind == "text" else len(people)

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
            episode.pieces = plan_pieces(episode.windows, seconds, per_scene)
            episodes.append(episode)
        total_pieces = sum(len(e.pieces) for e in episodes)
        emit({"type": "started", "searchId": search_id, "route": "gemini", "episodeCount": len(episodes),
              "pieceCount": total_pieces, "pieceSeconds": seconds, "defaultThreshold": DEFAULT_CUTOFF,
              "replayOnly": replay_only, "waitingEpisodes": int(request.get("waitingEpisodes") or 0)})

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

        def report(episode, index, answers, cached):
            """Clip lines for one answered piece, then the episode's progress."""
            piece = episode.pieces[index]
            for scene, scores in scene_results(kind, piece, answers, roles):
                if scores is None:
                    with counts_lock:
                        counts["unanswered"] += 1
                    continue
                score = best_included(scores, roles)
                still = still_for(episode, scene) if max(scores) >= STILL_FLOOR else ""
                emit({"type": "clip", "searchId": search_id, "episodeId": episode.id, "clipId": scene["id"],
                      "sceneIndex": scene["index"], "start": scene["start"], "end": scene["end"],
                      "sourceStart": scene["sourceStart"], "sourceEnd": scene["sourceEnd"], "fps": scene.get("fps"),
                      "score": round(score, 6), "characters": [{"score": round(s, 6)} for s in scores],
                      "status": "scored", "still": still, "stills": [], "cached": cached,
                      "detail": {"route": "gemini", "piece": index + 1}})
                with counts_lock:
                    counts["scored"] += 1
                    if score >= DEFAULT_CUTOFF:
                        counts["matches"] += 1
            with counts_lock:
                episode.done += len(piece)
                counts["pieces"] += 1
                done, total = episode.done, episode.total
                pieces_done = counts["pieces"]
            emit({"type": "progress", "searchId": search_id, "episodeId": episode.id, "stage": "gemini",
                  "done": min(done, total), "total": total, "percent": round(100.0 * min(done, total) / total, 1),
                  "piecesDone": pieces_done, "pieces": total_pieces, "elapsedSeconds": elapsed()})

        # 1. Saved answers: shown at once, nothing sent. Stills a cleared
        # cache lost are made again, a few at a time.
        todo, replays = [], []
        for episode in episodes:
            for index, piece in enumerate(episode.pieces):
                saved_key = piece_key(episode.fingerprint, piece, spec, video_settings)
                saved = store.load(episode.fingerprint, saved_key)
                if saved is not None:
                    replays.append((episode, index, saved["answers"]))
                else:
                    todo.append((episode, index, saved_key))
        if replays:
            def replay(item):
                if token.cancelled():
                    raise gemini_api.Cancelled()
                report(item[0], item[1], item[2], True)

            with ThreadPoolExecutor(max_workers=3) as pool:
                for future in [pool.submit(replay, item) for item in replays]:
                    future.result()
            counts["replayed"] = len(replays)
        if replay_only:
            for episode, index, _key in todo:
                with counts_lock:
                    counts["unanswered"] += len(episode.pieces[index])
            todo = []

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
                """A problem every piece would hit: stop the others now."""
                with counts_lock:
                    if isinstance(stop["error"], gemini_api.DecisionError):
                        return
                    stop["error"] = error
                for process in list(token.processes):
                    try:
                        process.kill()
                    except OSError:
                        pass

            window = gemini_api.TokenWindow(gemini_api.TOKEN_BUDGET[tier], root / "minute-window.json", clock=wall)
            client = gemini_api.DecisionClient(key, window, cancelled=halted, post=post, sleep=sleep,
                                               clock=clock, on_wait=on_wait)
            cpu = os.cpu_count() or 4
            builders = threading.Semaphore(max(1, min(3, cpu // 4)))
            senders = 6 if tier == "paid" else 4

            def one_piece(task):
                try:
                    return piece_job(task)
                except gemini_api.DecisionError as error:
                    if error.fatal:
                        halt(error)
                    raise

            def piece_job(task):
                episode, index, saved_key = task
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
                                           token, cwd=str(folder))
                    if problem:
                        emit({"type": "log", "message": f"Piece {index + 1} of {episode.path}: {problem[-600:]}"})
                        raise gemini_api.DecisionError("refused", "This part of the episode could not be read.")
                    video = (folder / "piece.mp4").read_bytes()
                    if stop["error"] is not None:
                        raise Stopped()
                    length = piece[-1]["sourceEnd"] - piece[0]["sourceStart"]
                    questions = build_questions(kind, piece, people, query)
                    stills = sum(len(person["pictures"]) for person in people)
                    planned = gemini_api.planned_tokens(length, stills, len(questions), PIECE_FPS)
                    data = client.ask(build_parts(kind, video, people, clear), questions, planned)
                    answers = normalise_answers(data.get("answers"))
                    if not answers:
                        raise gemini_api.DecisionError("answer", gemini_api.MESSAGES["answer"])
                    store.save(episode.fingerprint, saved_key, answers, gemini_api.used_tokens(data, planned))
                finally:
                    shutil.rmtree(folder, ignore_errors=True)
                report(episode, index, answers, False)

            with ThreadPoolExecutor(max_workers=senders) as pool:
                futures = [(task, pool.submit(one_piece, task)) for task in todo]
                for (episode, index, _key), future in futures:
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
              "matchesAtDefault": counts["matches"], "pieces": total_pieces, "replayedPieces": counts["replayed"],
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
