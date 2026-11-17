"""The search job: one episode, one reference, one line per clip as scored.

Request (JSON object; see the hand-off for the full shape):
{"episode": path, "clips": [{"id", "start", "end"}], "reference": {"clipIds": [...], "images": [...]},
 "matcher": name, "matcherSettings": {}, "detector": "person"|"head",
 "samplePositions": [0.25, 0.5, 0.75], "frameHeight": 720, "device": "auto"|"cpu"|"gpu",
 "workers": 4, "searchId": any}
"""

import time
from pathlib import Path

from . import cache, frames as frames_mod
from .pipeline import (
    MAX_REFERENCES, CancelToken, Cancelled, ClipSpec, Engine, ScoreLog, SearchSettings, VideoSource, clip_line,
)
from .matchers.base import DailyLimitReached, SearchCancelled


def parse_request(request):
    if not isinstance(request, dict):
        raise ValueError("The search request must be a JSON object.")
    episode = request.get("episode")
    if not episode or not Path(episode).is_file():
        raise ValueError(f"Episode file not found: {episode!r}.")
    clips = []
    for number, item in enumerate(request.get("clips") or []):
        try:
            start, end = float(item["start"]), float(item["end"])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"Clip {number} needs numeric start and end.") from None
        if end <= start:
            raise ValueError(f"Clip {item.get('id', number)} ends before it starts.")
        clips.append(ClipSpec(str(item.get("id", number)), start, end))
    if not clips:
        raise ValueError("The search request has no clips.")
    reference = request.get("reference") or {}
    ref_ids = [str(value) for value in reference.get("clipIds") or []]
    ref_images = [str(value) for value in reference.get("images") or []]
    if not 1 <= len(ref_ids) + len(ref_images) <= MAX_REFERENCES:
        raise ValueError(f"Pick 1 to {MAX_REFERENCES} reference clips or pictures (got {len(ref_ids) + len(ref_images)}).")
    known = {clip.clip_id for clip in clips}
    for value in ref_ids:
        if value not in known:
            raise ValueError(f"Reference clip {value!r} is not in the clip list.")
    for value in ref_images:
        if not Path(value).is_file():
            raise ValueError(f"Reference picture not found: {value!r}.")
    settings = SearchSettings(
        matcher=str(request.get("matcher") or "colour-standin"),
        matcher_settings=dict(request.get("matcherSettings") or {}),
        detector=str(request.get("detector") or "person"),
        positions=tuple(request.get("samplePositions") or frames_mod.DEFAULT_POSITIONS),
        frame_height=int(request.get("frameHeight") or frames_mod.DEFAULT_FRAME_HEIGHT),
        device=str(request.get("device") or "auto"),
        workers=int(request.get("workers") or frames_mod.DEFAULT_WORKERS),
        root=request.get("cacheRoot"),
    )
    if settings.device not in ("auto", "cpu", "gpu"):
        raise ValueError(f"device must be auto, cpu or gpu (got {settings.device!r}).")
    return settings, VideoSource(str(episode), clips), ref_ids, ref_images


def run_search(request, emit, cancel=None, detector_factory=None):
    """Runs one search, emitting JSON-able dicts. Returns the exit code:
    0 done, 1 error, 2 cancelled."""
    started = time.perf_counter()
    cancel = cancel or CancelToken()
    search_id = request.get("searchId") if isinstance(request, dict) else None
    emitted = set()
    engine = None

    def elapsed():
        return round(time.perf_counter() - started, 2)

    def progress(stage, done, total, message):
        emit({"type": "progress", "stage": stage, "percent": round(100.0 * done / total, 1) if total else 100.0,
              "message": message, "elapsedSeconds": elapsed(), "done": done, "total": total,
              "usage": engine.ctx.usage.snapshot() if engine else {}})

    try:
        settings, source, ref_ids, ref_images = parse_request(request)
        engine = Engine(settings, cancel, log=lambda message: emit({"type": "log", "message": message}),
                        detector_factory=detector_factory)
        matcher = engine.matcher
        emit({"type": "started", "searchId": search_id, "matcher": matcher.name, "matcherLabel": matcher.label,
              "standIn": matcher.stand_in, "defaultThreshold": matcher.default_threshold,
              "usesNetwork": matcher.uses_network, "detector": settings.detector, "device": settings.device,
              "clipCount": len(source.clips)})
        progress("probe", 0, 1, "Reading the episode")
        engine.probe(source)
        total = len(source.clips)
        by_id = {clip.clip_id: clip for clip in source.clips}
        ref_specs = [by_id[value] for value in ref_ids]
        ref_keys = {spec.key for spec in ref_specs}
        progress("reference", 0, total, "Preparing the reference")
        ref_views = list(engine.prepare(source, ref_specs))
        ref_views += [engine.image_reference(path) for path in ref_images]
        reference = matcher.prepare_reference(ref_views)
        reference_key = engine.reference_key(
            [f"clip:{source.fingerprint}:{spec.key}" for spec in ref_specs]
            + [f"image:{cache.content_fingerprint(path)}" for path in ref_images])
        log = ScoreLog(engine.scores_file(source.fingerprint, reference_key))
        cached_count = 0
        remaining = []
        for spec in source.clips:
            saved = log.saved.get(spec.key)
            if saved is None or saved.get("type") != "clip":
                remaining.append(spec)
                continue
            line = {k: v for k, v in saved.items() if k != "clipKey"}
            line.update({"searchId": search_id, "clipId": spec.clip_id, "start": spec.start, "end": spec.end,
                         "cached": True, "isReference": spec.key in ref_keys})
            emit(line)
            emitted.add(spec.clip_id)
            cached_count += 1
        if cached_count:
            progress("search", len(emitted), total, f"{cached_count} clips already scored for this reference")

        def score(batch):
            for view, result in engine.score_views(reference, batch):
                engine.check()
                line = clip_line(search_id, view, result, cached=False, is_reference=view.key in ref_keys)
                log.append(view.key, line)
                emit(line)
                emitted.add(view.clip_id)
                progress("search", len(emitted), total, f"{len(emitted)} of {total} clips scored")

        batch, size = [], max(1, int(matcher.score_batch_size))
        for view in engine.prepare(source, remaining):
            batch.append(view)
            if len(batch) >= size:
                score(batch)
                batch = []
        if batch:
            score(batch)
        emit(_done_line(search_id, engine, source, emitted, elapsed()))
        return 0
    except (Cancelled, SearchCancelled):
        emit({"type": "cancelled", "searchId": search_id, "scoredSoFar": len(emitted), "elapsedSeconds": elapsed()})
        return 2
    except DailyLimitReached as error:
        for spec in source.clips:
            if spec.clip_id not in emitted:
                emit({"type": "clip", "searchId": search_id, "clipId": spec.clip_id, "start": spec.start,
                      "end": spec.end, "score": None, "status": "error", "best": None, "cutoutCounts": [],
                      "unavailableFrames": [], "cached": False, "isReference": False, "detail": {},
                      "error": str(error)})
        done = _done_line(search_id, engine, source, emitted, elapsed())
        done["stoppedEarly"] = str(error)
        emit(done)
        return 0
    except Exception as error:  # noqa: BLE001 - reported to the UI as one error line
        emit({"type": "error", "searchId": search_id, "message": f"{error}" or type(error).__name__})
        return 1
    finally:
        if engine is not None:
            engine.close()


def _done_line(search_id, engine, source, emitted, elapsed):
    return {"type": "done", "searchId": search_id, "clipCount": len(source.clips), "scored": len(emitted),
            "counts": dict(engine.counts), "timings": {k: round(v, 2) for k, v in engine.timings.items()},
            "stageSpans": dict(engine.spans), "providers": engine.providers, "devices": engine.devices(),
            "usage": engine.ctx.usage.snapshot(), "elapsedSeconds": elapsed}
