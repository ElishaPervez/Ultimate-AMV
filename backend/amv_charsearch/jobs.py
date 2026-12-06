"""The two jobs the Character Search page runs.

scan: one episode, run in the background when the episode is added. Reads
  the stills, finds the characters and saves each scene's CCIP numbers, so
  later searches only compare saved numbers. If a search is active (sent in
  the request, or later as a {"type": "set-search", ...} line on stdin), each
  scene is also scored the moment its numbers exist, so matches appear while
  the episode is still scanning.
  Request: {"episodeId", "episode": path, "scenes": [{"index", "start", "end"}],
            "fps", "device": "cpu"|"gpu"|"auto", "search": {"searchId", "characters"} | null}

faces: the "no face visible" check (faces.py) over the stills a finished
  scan saved, once per episode; run after each scan and as a one-time
  catch-up for older scans. Resumes after the last saved scene.
  Request: {"episodeId", "episode", "scenes", "fps", "device"} (as scan)

gallery: every head of one scanned episode for the page's head gallery
  (gallery.py), with a look order and each head's closest heads. Saved next
  to the scan and reused while current. Loads no model.
  Request: {"episodeId", "episode", "scenes", "fps"} (as scan)

search: one reference set over every scanned episode the page sends, in one
  process (the models load once). Scores already saved for this reference are
  replayed at once; anything missing is computed and saved.
  Request: {"searchId", "episodes": [{"episodeId", "episode", "scenes", "fps"}],
            "reference": {"characters": [{"id", "role", "images": [...]}, ...]}, "device"}
  ({"images": [...]} in place of "characters" is one character.)
  A picture with no character in it is left out (a "reference-note" line
  lists it); a card left with no picture stops the search when it is an
  Include card ("search-error") and is skipped when it is an Exclude card.
  A head picked from a scan uses its saved fingerprint (pipeline.HEAD_RECORD_SUFFIX).

Every clip line carries "characters": one {"score", "frame", "cutout"} per
character, in the request's order. Whether a character counts as included or
excluded, and the strictness, are applied by the page, so changing either
needs no new job.

Both print one JSON object per line. Scene times are made with the same
padding as Scene Splitter (scenes.py): stills and previews use the padded
times ("start" / "end"); export would use the raw ones ("sourceStart" /
"sourceEnd"). The detector and matcher are fixed here, in one place, so a
scan and a later search always name the same saved files.
"""

import queue
import time
from pathlib import Path

from . import cache, detector as detector_mod, faces, frames as frames_mod
from .matchers.base import SearchCancelled
from .pipeline import (
    MAX_REFERENCES, NO_CHARACTER_MESSAGE, CancelToken, Cancelled, ClipSpec, Engine, NoCharacterInReference, ScoreLog,
    SearchSettings, VideoSource, clip_line,
)
from .scenes import scene_windows

MAX_CHARACTERS = 10    # character cards per search (each holds up to MAX_REFERENCES pictures)
APP_MATCHER = "ccip"   # the matcher plug-in point: change the engine here
APP_DETECTOR = "head"  # head cut-outs beat whole bodies on the labelled clips (see ccip-handoff.md)
PROGRESS_EVERY = 0.4   # seconds between progress lines


def app_settings(request):
    device = str(request.get("device") or "cpu")
    if device not in ("auto", "cpu", "gpu"):
        raise ValueError(f"device must be auto, cpu or gpu (got {device!r}).")
    return SearchSettings(
        matcher=str(request.get("matcher") or APP_MATCHER),
        matcher_settings=dict(request.get("matcherSettings") or {}),
        detector=str(request.get("detector") or APP_DETECTOR),
        device=device,
        workers=int(request.get("workers") or frames_mod.DEFAULT_WORKERS),
        root=request.get("cacheRoot"),
    )


def episode_source(item):
    """(VideoSource, {clip id: scene window}) for one episode of a request."""
    path = item.get("episode")
    if not path or not Path(path).is_file():
        raise FileNotFoundError(f"Episode file not found: {path!r}.")
    fps = item.get("fps")
    windows = scene_windows(item.get("scenes") or [], fps)
    if not windows:
        raise ValueError("The episode has no scenes.")
    for window in windows:
        window["fps"] = fps
    specs = [ClipSpec(w["id"], w["start"], w["end"]) for w in windows]
    return VideoSource(str(path), specs), {w["id"]: w for w in windows}


UNREADABLE_MESSAGE = ("This episode could not be read: the file looks incomplete or damaged. "
                      "Check that it plays, or download it again.")


def probe_episode(engine, source):
    """engine.probe with a readable message for a damaged or unfinished file
    (the video tool's own output goes in "detail" for the log)."""
    try:
        engine.probe(source)
    except FileNotFoundError:
        raise
    except Exception as error:  # noqa: BLE001 - ffprobe failures come in several types
        raise UnreadableEpisode(str(error)) from None


class UnreadableEpisode(ValueError):
    def __init__(self, detail):
        super().__init__(UNREADABLE_MESSAGE)
        self.detail = str(detail)[-2000:]


def reference_images(images):
    images = [str(value) for value in images or []]
    if not 1 <= len(images) <= MAX_REFERENCES:
        raise ValueError(f"Add 1 to {MAX_REFERENCES} reference pictures (got {len(images)}).")
    for value in images:
        if not Path(value).is_file():
            raise ValueError(f"Reference picture not found: {value!r}.")
    return images


def reference_characters(reference):
    """The characters of a search: {"id", "role", "images"} each, in card
    order. Accepts {"characters": [{"id", "role", "images"}, ...]} or an
    older single {"images": [...]} (one character). A missing role (requests
    from before roles were sent) counts as include."""
    reference = reference or {}
    if reference.get("characters") is not None:
        items = [item or {} for item in reference.get("characters") or []]
    else:
        items = [{"images": reference.get("images")}]
    characters = [{"id": str(item.get("id") or ""),
                   "role": "exclude" if item.get("role") == "exclude" else "include",
                   "images": reference_images(item.get("images"))} for item in items]
    if not 1 <= len(characters) <= MAX_CHARACTERS:
        raise ValueError(f"Add 1 to {MAX_CHARACTERS} characters (got {len(characters)}).")
    return characters


class NoUsablePicture(NoCharacterInReference):
    """An Include card where no picture shows a character: the search cannot
    run. refused: every picture left out ({"character", "characterId",
    "picture", "path"}); blocked: the numbers of the Include cards left with
    no picture."""

    def __init__(self, refused, blocked, message):
        super().__init__(refused[0]["path"] if refused else "", message)
        self.refused, self.blocked = refused, blocked


def _usable(engine, view):
    if not view.cutouts:
        return False
    if engine.matcher.keeps_numbers:
        numbers = view.numbers
        return numbers is not None and any(len(values) for values in numbers.arrays.values())
    return True


def prepare_reference(engine, characters):
    """(prepared reference, reference key, notes) for the characters of a
    search (reference_characters). Raises NoUsablePicture.

    A picture in which no character is found is left out and listed in
    notes["refused"]; the search runs with the card's other pictures. A card
    left with no picture blocks the search when it is an Include card, and is
    skipped when it is an Exclude card (notes["skipped"]; it scores 0 in every
    scene, so it hides nothing).

    One character keeps the old key, so scores saved before characters
    existed are reused. Several characters get a key that also records which
    picture belongs to which character, in card order: the saved per-character
    scores are listed in that order. Only the pictures really used are in the
    key, plus each skipped card's number."""
    groups, entries, refused = [], [], []
    for number, character in enumerate(characters):
        views, keys = [], []
        for index, path in enumerate(character["images"]):
            try:
                view, entry = engine.reference_view(path)
            except NoCharacterInReference:
                view = entry = None
            if view is None or not _usable(engine, view):
                refused.append({"character": number, "characterId": character["id"], "picture": index, "path": path})
                continue
            views.append(view)
            keys.append(entry)
        groups.append(views)
        entries.append(keys)
    empty = [number for number, views in enumerate(groups) if not views]
    blocked = [number for number in empty if characters[number]["role"] != "exclude"]
    if blocked:
        if len(characters) == 1 and len(characters[0]["images"]) == 1:
            message = NO_CHARACTER_MESSAGE
        else:
            cards = ", ".join(f"card {number + 1}" for number in blocked)
            message = (f"No character found in any picture of {cards}. Use a clear still of the character, "
                       "taken from the anime itself.")
        raise NoUsablePicture(refused, blocked, message)
    skipped = [{"character": number, "characterId": characters[number]["id"]} for number in empty]
    notes = {"refused": refused, "skipped": skipped}
    if len(groups) == 1:
        return engine.matcher.prepare_reference(groups[0]), engine.reference_key(entries[0]), notes
    reference = engine.matcher.prepare_cast(groups)
    key = engine.reference_key([f"character:{number}:{entry}" for number, keys in enumerate(entries) for entry in keys]
                               + [f"skipped:{item['character']}" for item in skipped])
    return reference, key, notes


def reference_note_line(search_id, notes, episode_id=None):
    """Pictures left out of a search that still runs (None when there are none)."""
    if not notes["refused"] and not notes["skipped"]:
        return None
    count = len(notes["refused"])
    message = f"No character found in {count} picture{'s' if count != 1 else ''}; the search runs without {'them' if count != 1 else 'it'}."
    line = {"type": "reference-note", "searchId": search_id, "refused": notes["refused"],
            "skipped": notes["skipped"], "message": message}
    if episode_id is not None:
        line["episodeId"] = episode_id
    return line


def character_scores(line):
    """Each character's score for one scene line, in card order. A
    one-character search (and every score saved before characters existed)
    has a single entry: the scene's own score."""
    detail = line.get("detail") or {}
    if isinstance(detail.get("characters"), list):
        return detail["characters"]
    best = line.get("best") or {}
    entry = {"score": line.get("score") if line.get("score") is not None else 0.0}
    if best.get("frame") is not None:
        entry.update({"frame": best.get("frame"), "cutout": best.get("cutout")})
    return [entry]


def reference_error_line(search_id, error, episode_id=None):
    line = {"type": "search-error", "searchId": search_id, "message": str(error)}
    if isinstance(error, NoCharacterInReference):
        line.update({"code": "no-character-in-reference", "reference": error.reference})
    if isinstance(error, NoUsablePicture):
        line.update({"refused": error.refused, "blocked": error.blocked})
    if episode_id is not None:
        line["episodeId"] = episode_id
    return line


def app_clip_line(engine, source, episode_id, window, line):
    """A clip line for the page: the pipeline's line plus the episode, the raw
    and padded scene times and the saved still to show on the tile."""
    best = line.get("best") or {}
    frame = best.get("frame")
    if frame is None:
        frame = len(engine.positions) // 2  # the middle still
    line = dict(line)
    line.pop("clipKey", None)
    if line.get("status") == "error":
        characters = None
    else:
        characters = character_scores(line)
    if isinstance(line.get("detail"), dict) and "characters" in line["detail"]:
        line["detail"] = {k: v for k, v in line["detail"].items() if k != "characters"}
    key = cache.clip_key(window["start"], window["end"])
    detail = line.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("heads"), list):
        checked = episode_faces(engine, source)
        if checked.done:
            line["detail"] = dict(detail, heads=checked.apply(key, detail["heads"]))
    line.update({
        "characters": characters,
        "episodeId": episode_id, "clipId": window["id"], "sceneIndex": window["index"],
        "start": window["start"], "end": window["end"],
        "sourceStart": window["sourceStart"], "sourceEnd": window["sourceEnd"], "fps": window.get("fps"),
        "still": engine.still_path(source, key, frame),
        # Every saved still, so the preview can show each head's box on it.
        "stills": [engine.still_path(source, key, index) for index in range(len(engine.positions))],
    })
    return line


def episode_faces(engine, source):
    """The episode's saved face check (faces.py), read once per job."""
    known = getattr(engine, "_episode_faces", None)
    if known is None:
        known = engine._episode_faces = {}
    if source.fingerprint not in known:
        folder = faces.faces_dir(engine.store(source).base, engine.sample_key)
        known[source.fingerprint] = faces.EpisodeFaces(folder, [spec.key for spec in source.clips])
    return known[source.fingerprint]


def clean_leftovers(engine, source, emit):
    """Deletes the half-written temporary files a Pause (the job is killed
    if it does not stop at once) or a power cut left in this episode's scan
    folder. Logged when there were any."""
    base = engine.store(source).base
    if not base.is_dir():
        return
    removed = cache.remove_leftovers(base)
    if removed:
        emit({"type": "log", "message": f"Removed {removed} half-written file{'s' if removed != 1 else ''} left by an earlier stop."})


def device_now(engine):
    """What each model runs on right now ("gpu" / "cpu", None if not loaded)."""
    detector = getattr(engine._detector, "device", None) if engine._detector is not None else None
    return {"detector": detector, "matcher": getattr(engine.matcher, "device", None)}


class _Throttle:
    def __init__(self, every=PROGRESS_EVERY):
        self.every, self.last = every, 0.0

    def ready(self, force=False):
        now = time.perf_counter()
        if force or now - self.last >= self.every:
            self.last = now
            return True
        return False


def _models_progress(emit, started, job, message="Getting the character finder ready"):
    throttle = _Throttle()

    def progress(received, total):
        if throttle.ready(received >= total):
            emit({"type": "progress", **job, "stage": "models",
                  "percent": round(100.0 * received / total, 1) if total else 100.0,
                  "message": message,
                  "receivedBytes": received, "totalBytes": total,
                  "elapsedSeconds": round(time.perf_counter() - started, 2)})

    return progress


# -- search ---------------------------------------------------------------------

def run_search_many(request, emit, cancel=None, detector_factory=None):
    """Returns the exit code: 0 done, 1 error, 2 cancelled."""
    started = time.perf_counter()
    cancel = cancel or CancelToken()
    search_id = request.get("searchId") if isinstance(request, dict) else None
    engine = None
    scored = matches = 0

    def elapsed():
        return round(time.perf_counter() - started, 2)

    try:
        if not isinstance(request, dict):
            raise ValueError("The search request must be a JSON object.")
        characters = reference_characters(request.get("reference"))
        episodes = list(request.get("episodes") or [])
        engine = Engine(app_settings(request), cancel, log=lambda message: emit({"type": "log", "message": message}),
                        detector_factory=detector_factory)
        emit({"type": "started", "searchId": search_id, "episodeCount": len(episodes),
              "matcher": engine.matcher.name, "defaultThreshold": engine.matcher.default_threshold,
              "device": engine.settings.device})
        engine.ensure_models(_models_progress(emit, started, {"searchId": search_id}))
        try:
            reference, reference_key, notes = prepare_reference(engine, characters)
        except NoCharacterInReference as error:
            emit(reference_error_line(search_id, error))
            return 1
        note = reference_note_line(search_id, notes)
        if note:
            emit(note)
        threshold = engine.matcher.default_threshold
        for item in episodes:
            engine.check()
            episode_id = item.get("episodeId")
            try:
                source, windows = episode_source(item)
                probe_episode(engine, source)
            except (OSError, ValueError) as error:
                emit({"type": "episode-error", "searchId": search_id, "episodeId": episode_id, "message": str(error),
                      "detail": getattr(error, "detail", None)})
                continue
            total = len(source.clips)
            log = ScoreLog(engine.scores_file(source.fingerprint, reference_key))
            done = 0
            throttle = _Throttle()

            def send(window, line):
                nonlocal done, scored, matches
                emit(app_clip_line(engine, source, episode_id, window, line))
                done += 1
                scored += 1
                if line.get("status") == "scored" and (line.get("score") or 0) >= threshold:
                    matches += 1
                if throttle.ready(done == total):
                    emit({"type": "progress", "searchId": search_id, "episodeId": episode_id, "stage": "search",
                          "done": done, "total": total, "percent": round(100.0 * done / total, 1),
                          "elapsedSeconds": elapsed(), "devices": device_now(engine)})

            remaining = []
            store = engine.store(source)
            clean_leftovers(engine, source, emit)
            for spec in source.clips:
                saved = log.saved.get(spec.key)
                if saved is None or saved.get("type") != "clip":
                    remaining.append(spec)
                    continue
                # A scene scored with stills that could not be read: its
                # stills get another try (pipeline.needs_reading_again).
                if saved.get("unavailableFrames") and store.stills_need_retry(spec.key):
                    remaining.append(spec)
                    continue
                line = dict(saved)
                line.update({"searchId": search_id, "cached": True})
                send(windows[spec.clip_id], line)
            for view in engine.prepare(source, remaining):
                for scored_view, result in engine.score_views(reference, [view]):
                    engine.check()
                    line = clip_line(search_id, scored_view, result)
                    log.append(scored_view.key, line)
                    send(windows[scored_view.clip_id], line)
        emit({"type": "done", "searchId": search_id, "scored": scored, "matchesAtDefault": matches,
              "counts": dict(engine.counts), "timings": {k: round(v, 2) for k, v in engine.timings.items()},
              "devices": engine.devices(), "elapsedSeconds": elapsed()})
        return 0
    except (Cancelled, SearchCancelled):
        emit({"type": "cancelled", "searchId": search_id, "scoredSoFar": scored, "elapsedSeconds": elapsed()})
        return 2
    except Exception as error:  # noqa: BLE001 - reported to the page as one error line
        emit({"type": "error", "searchId": search_id, "message": f"{error}" or type(error).__name__})
        return 1
    finally:
        if engine is not None:
            engine.close()


# -- scan -----------------------------------------------------------------------

class _LiveSearch:
    """The search being scored while the episode scans."""

    def __init__(self, search_id, reference, log):
        self.search_id, self.reference, self.log = search_id, reference, log


def run_scan(request, emit, cancel=None, commands=None, detector_factory=None):
    """Returns the exit code: 0 done, 1 error, 2 cancelled. commands: a
    queue.Queue of dicts read from stdin ({"type": "set-search", "searchId",
    "characters"} or an older "images"; a null searchId stops live scoring)."""
    started = time.perf_counter()
    cancel = cancel or CancelToken()
    commands = commands or queue.Queue()
    episode_id = request.get("episodeId") if isinstance(request, dict) else None
    engine = None
    done = 0

    def elapsed():
        return round(time.perf_counter() - started, 2)

    try:
        if not isinstance(request, dict):
            raise ValueError("The scan request must be a JSON object.")
        source, windows = episode_source(request)
        engine = Engine(app_settings(request), cancel, log=lambda message: emit({"type": "log", "message": message}),
                        detector_factory=detector_factory)
        total = len(source.clips)
        emit({"type": "started", "episodeId": episode_id, "sceneCount": total, "matcher": engine.matcher.name,
              "device": engine.settings.device})
        engine.ensure_models(_models_progress(emit, started, {"episodeId": episode_id}))
        probe_episode(engine, source)
        clean_leftovers(engine, source, emit)
        kept = []      # scanned scenes (numbers only; their stills were released)
        live = None

        def score(views):
            for view, result in engine.score_views(live.reference, views):
                line = clip_line(live.search_id, view, result)
                live.log.append(view.key, line)
                emit(app_clip_line(engine, source, episode_id, windows[view.clip_id], line))

        def activate(command):
            nonlocal live
            search_id = command.get("searchId")
            if search_id is None:
                live = None
                return
            try:
                reference, key, notes = prepare_reference(engine, reference_characters(command))
            except (NoCharacterInReference, ValueError) as error:
                live = None
                emit(reference_error_line(search_id, error, episode_id))
                return
            live = _LiveSearch(search_id, reference, ScoreLog(engine.scores_file(source.fingerprint, key)))
            note = reference_note_line(search_id, notes, episode_id)
            if note:
                emit(note)
            emit({"type": "live-search", "episodeId": episode_id, "searchId": search_id, "alreadyScanned": len(kept)})
            score(kept)

        def poll():
            while True:
                try:
                    command = commands.get_nowait()
                except queue.Empty:
                    return
                if isinstance(command, dict) and command.get("type") == "set-search":
                    activate(command)

        if request.get("search"):
            activate({"type": "set-search", **request["search"]})
        throttle = _Throttle()
        with_stills = 0

        def report(force=False):
            """One progress line: the step the scan is on and that step's
            percent. "stills" while scenes are still being read from the
            video; then "characters" (finding and recognising the
            characters), whose percent counts finished scenes."""
            if not throttle.ready(force):
                return
            if with_stills < total:
                step, percent = "stills", 100.0 * with_stills / total
            else:
                step, percent = "characters", 100.0 * done / total
            emit({"type": "progress", "episodeId": episode_id, "stage": "scan", "step": step, "done": done,
                  "total": total, "stillsDone": with_stills, "percent": round(percent, 1),
                  "elapsedSeconds": elapsed(), "devices": device_now(engine)})

        def stills_ready():
            nonlocal with_stills
            with_stills += 1
            report(with_stills == total)

        report(True)
        for view in engine.prepare(source, source.clips, on_progress=stills_ready):
            engine.check()
            poll()
            done += 1
            kept.append(view)
            if live is not None:
                score([view])
            report(done == total)
        poll()
        emit({"type": "done", "episodeId": episode_id, "sceneCount": total, "scanned": done,
              "liveSearchId": live.search_id if live else None,
              "counts": dict(engine.counts), "timings": {k: round(v, 2) for k, v in engine.timings.items()},
              "stageSpans": dict(engine.spans), "devices": engine.devices(), "elapsedSeconds": elapsed()})
        return 0
    except (Cancelled, SearchCancelled):
        emit({"type": "cancelled", "episodeId": episode_id, "scanned": done, "elapsedSeconds": elapsed()})
        return 2
    except Exception as error:  # noqa: BLE001 - reported to the page as one error line
        emit({"type": "error", "episodeId": episode_id, "message": f"{error}" or type(error).__name__,
              "detail": getattr(error, "detail", None)})
        return 1
    finally:
        if engine is not None:
            engine.close()


# -- face check -------------------------------------------------------------------

FACES_MODEL_MESSAGE = "Getting the face check ready"


def run_faces(request, emit, cancel=None, detector_factory=None):
    """The "no face visible" check of one scanned episode (faces.py). Returns
    the exit code: 0 done (or already done), 1 error, 2 cancelled. Lines:
    started, progress ("models" while the face model downloads, then
    "faces"), done | cancelled | error."""
    from . import gpu_runtime

    gpu_runtime.set_job("faces")  # one model only: it needs less room on the graphics card than a scan
    started = time.perf_counter()
    cancel = cancel or CancelToken()
    episode_id = request.get("episodeId") if isinstance(request, dict) else None
    engine = None

    def elapsed():
        return round(time.perf_counter() - started, 2)

    try:
        if not isinstance(request, dict):
            raise ValueError("The face check request must be a JSON object.")
        source, _windows = episode_source(request)
        engine = Engine(app_settings(request), cancel, log=lambda message: emit({"type": "log", "message": message}))
        source.fingerprint = cache.content_fingerprint(source.path)
        store = engine.store(source)
        clean_leftovers(engine, source, emit)
        folder = faces.faces_dir(store.base, engine.sample_key)
        keys = [spec.key for spec in source.clips]
        marker = faces.read_done(folder, keys, store)
        if marker is not None:
            emit({"type": "done", "episodeId": episode_id, "alreadyDone": True, "scenes": marker.get("scenes"),
                  "stills": marker.get("stills"), "devices": {"faces": marker.get("device")},
                  "elapsedSeconds": elapsed()})
            return 0
        emit({"type": "started", "episodeId": episode_id, "sceneCount": len(keys), "device": engine.settings.device})
        spec = detector_mod.detector_spec(faces.DETECTOR)
        if detector_factory is None:
            # The first run downloads the face model, exactly as the scan
            # downloads the head finder.
            engine.ensure_models(_models_progress(emit, started, {"episodeId": episode_id}, FACES_MODEL_MESSAGE),
                                 specs=[spec])
            engine.check()
            detector = detector_mod.create_detector(faces.DETECTOR, engine.settings.device,
                                                    log=lambda message: emit({"type": "log", "message": message}))
        else:
            detector = detector_factory()
        device = getattr(detector, "device", None)
        emit({"type": "log", "message": f"Face check loaded on {', '.join(getattr(detector, 'providers', []) or ['cpu'])}."})
        throttle = _Throttle()

        def progress(done, total):
            if throttle.ready(done >= total):
                emit({"type": "progress", "episodeId": episode_id, "stage": "faces", "done": done, "total": total,
                      "percent": round(100.0 * done / total, 1) if total else 100.0, "elapsedSeconds": elapsed(),
                      "devices": {"faces": device}})

        summary = faces.check_episode(store, folder, keys, detector, check=engine.check, progress=progress)
        emit({"type": "done", "episodeId": episode_id, **summary, "devices": {"faces": device},
              "elapsedSeconds": elapsed()})
        return 0
    except (Cancelled, SearchCancelled):
        emit({"type": "cancelled", "episodeId": episode_id, "elapsedSeconds": elapsed()})
        return 2
    except Exception as error:  # noqa: BLE001 - reported to the page as one error line
        emit({"type": "error", "episodeId": episode_id, "message": f"{error}" or type(error).__name__})
        return 1
    finally:
        if engine is not None:
            engine.close()


# -- head gallery -------------------------------------------------------------------

def run_gallery(request, emit, cancel=None):
    """The head gallery of one scanned episode (gallery.py): reuses the saved
    one when it is still current, otherwise builds and saves it. Loads no
    model. Returns the exit code: 0 done, 1 error, 2 cancelled. Lines:
    done {"path", "heads", "cached"} | cancelled | error."""
    from . import gallery

    started = time.perf_counter()
    cancel = cancel or CancelToken()
    episode_id = request.get("episodeId") if isinstance(request, dict) else None
    engine = None

    def elapsed():
        return round(time.perf_counter() - started, 2)

    try:
        if not isinstance(request, dict):
            raise ValueError("The gallery request must be a JSON object.")
        source, windows = episode_source(request)
        engine = Engine(app_settings(request), cancel)
        source.fingerprint = cache.content_fingerprint(source.path)
        keys = [spec.key for spec in source.clips]
        store = engine.store(source)
        faces_done = faces.read_done(faces.faces_dir(store.base, engine.sample_key), keys) is not None
        path = gallery.gallery_path(engine, source)
        saved = gallery.read_saved(path, keys, faces_done)
        cached = saved is not None
        if saved is None:
            saved = gallery.build(engine, source, windows, check=engine.check)
            engine.check()
            gallery.save(path, saved)
        emit({"type": "done", "episodeId": episode_id, "path": str(path), "heads": len(saved["heads"]),
              "cached": cached, "facesDone": saved.get("facesDone"), "elapsedSeconds": elapsed()})
        return 0
    except (Cancelled, SearchCancelled):
        emit({"type": "cancelled", "episodeId": episode_id, "elapsedSeconds": elapsed()})
        return 2
    except Exception as error:  # noqa: BLE001 - reported to the page as one error line
        emit({"type": "error", "episodeId": episode_id, "message": f"{error}" or type(error).__name__})
        return 1
    finally:
        if engine is not None:
            engine.close()
