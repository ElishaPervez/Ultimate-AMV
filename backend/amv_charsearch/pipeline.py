"""Character search pipeline: frames -> cutouts -> matcher numbers -> scores.

Every stage is saved per clip under the app's cache folder (see cache.py),
keyed by the episode's content fingerprint plus the settings that shape that
stage, so:
- a second search on the same episode (any character) reads no video and
  runs no detector: frames and cutouts are already saved;
- a keeps-numbers matcher describes each clip once; later searches only
  compare saved numbers;
- scores are saved per reference, so repeating a search (or a web matcher
  re-run) costs nothing; strictness is never applied here.
"""

import io
import json
import queue
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np

from . import cache, detector as detector_mod, frames as frames_mod
from .matchers import create_matcher
from .matchers.base import (
    ClipNumbers, ClipScore, ClipView, CutoutView, DailyLimitReached, FrameView, MatcherContext, SearchCancelled,
)

JPEG_QUALITY = 90
MAX_REFERENCES = 10
# Part of the saved-scores folder name. Bump when the rules that turn saved
# numbers into a clip's score change, so scores saved under the old rules are
# never replayed. "2": a clip where no character was found always scores 0
# (it was compared as a whole picture before).
# "3": each scene line also lists every head (box, closest card, junk reasons).
SCORE_RULES = "3"
NO_CHARACTER_MESSAGE = ("No character found in this image. Use a clear still of the character, "
                        "taken from the anime itself.")
STAGE_QUEUE = 64          # clips (saved stills, nothing in memory) waiting for the detector
VIEW_QUEUE = 16           # detected clips (decoded stills in memory) waiting for the matcher
DETECT_BATCH_WAIT = 0.25  # seconds the detector waits for more stills before running a part-full batch
DETECT_PREP_WORKERS = 4   # threads decoding and resizing stills for the detector
STILLS_DECODER_ENV = "ULTIMATE_AMV_CHARSEARCH_STILLS_DECODER"  # "cpu": development switch, see Engine.stills_on_card
# Stills are decoded on the card's video decoder only for these codecs. Timed
# 2026-12-06 on a quiet RTX 5060 Ti / i5-12400F, same pictures byte for byte:
# 10-bit HEVC 1080p 771 stills 32 s on the card against 47 s on the processor;
# H.264 1080p 450 stills 23.1 against 23.6 s (a tie, so not worth the extra
# graphics memory); AV1 1080p60 450 stills 31.5 against 23.7 s (slower).
STILLS_ON_CARD_CODECS = ("hevc",)


class CancelToken:
    """Set once by Cancel. Also kills every live ffmpeg at once."""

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


class Cancelled(Exception):
    pass


class NoCharacterInReference(ValueError):
    """A reference picture (or reference clip) in which the detector found no
    character. It is never compared as a whole picture: the page's search
    leaves that picture out (jobs.prepare_reference) and stops only when a
    card is left with no usable picture."""

    def __init__(self, reference, message=NO_CHARACTER_MESSAGE):
        super().__init__(message)
        self.reference = str(reference)


# A head picked from a scan (head gallery or "Add to card") is saved as a
# picture plus this record next to it, "<name>.head.json":
#   {"still": saved still path, "frame": still number in its scene,
#    "cutout": head number in that still, "cropBox": [x0, y0, x1, y1]}
# The search then uses the head's saved fingerprint from the scan instead of
# looking for a head inside the cut-out again (on a tight cut-out the head
# finder can miss: the back of a head, 104 x 132 pixels, build log 2026-11-15).
HEAD_RECORD_SUFFIX = ".head.json"


def head_record_path(path):
    path = Path(path)
    return path.with_name(path.stem + HEAD_RECORD_SUFFIX)


def read_head_record(path):
    """The picked-head record of a card picture, or None (a pasted or imported
    picture, or a record that is missing or damaged)."""
    record = cache.read_json(head_record_path(path))
    if not isinstance(record, dict):
        return None
    try:
        still = str(record["still"])
        frame, cutout = int(record["frame"]), int(record["cutout"])
        crop = [int(value) for value in record["cropBox"]]
    except (KeyError, TypeError, ValueError):
        return None
    if not still or len(crop) != 4 or frame < 0 or cutout < 0:
        return None
    return {"still": still, "frame": frame, "cutout": cutout, "cropBox": crop}


def _same_folder(a, b):
    import os

    return os.path.normcase(os.path.abspath(str(a))) == os.path.normcase(os.path.abspath(str(b)))


class _Stopped(Exception):
    """The consumer has gone; a stage thread unwinds quietly."""


class _Stage:
    """One pipeline stage on its own thread, feeding a bounded queue. The
    consumer's get() returns the next item, EMPTY (non-blocking and nothing
    ready yet) or END, and re-raises any error the stage hit (Cancelled too).
    Setting `stop` makes both sides unwind."""

    END = object()
    EMPTY = object()

    def __init__(self, name, stop, produce, maxsize=STAGE_QUEUE):
        self.stop = stop
        self.queue = queue.Queue(maxsize=maxsize)
        self.thread = threading.Thread(target=self._run, args=(produce,), name=name, daemon=True)
        self.thread.start()

    def put(self, item, kind="item"):
        while True:
            if self.stop.is_set():
                raise _Stopped()
            try:
                self.queue.put((kind, item), timeout=0.1)
                return
            except queue.Full:
                pass

    def _run(self, produce):
        try:
            produce(self.put)
            self.put(None, kind="end")
        except _Stopped:
            pass
        except BaseException as error:  # noqa: BLE001 - handed to the consumer
            try:
                self.put(error, kind="error")
            except _Stopped:
                pass

    def get(self, block=True, wait=None):
        """block=False: EMPTY at once if nothing is ready; wait=seconds: EMPTY
        after that long with nothing ready; otherwise wait for an item."""
        deadline = None if wait is None else time.perf_counter() + wait
        while True:
            if self.stop.is_set():
                raise _Stopped()
            try:
                if not block:
                    kind, item = self.queue.get_nowait()
                else:
                    left = 0.1 if deadline is None else min(0.1, max(0.0, deadline - time.perf_counter()))
                    kind, item = self.queue.get(timeout=left)
            except queue.Empty:
                if not block or (deadline is not None and time.perf_counter() >= deadline):
                    return self.EMPTY
                continue
            if kind == "end":
                return self.END
            if kind == "error":
                raise item
            return item

    def join(self, timeout=2.0):
        self.thread.join(timeout)


@dataclass
class ClipSpec:
    clip_id: str
    start: float
    end: float

    @property
    def key(self):
        return cache.clip_key(self.start, self.end)


@dataclass
class VideoSource:
    """One video file and the clips wanted from it."""

    path: str
    clips: List[ClipSpec]
    fingerprint: str = ""
    info: Dict[str, Any] = field(default_factory=dict)


def _image_loader(path):
    def load():
        from PIL import Image

        with Image.open(path) as image:
            return image.convert("RGB")

    return load


class _HeldImage:
    """A still already decoded for the detector, kept so the matcher's crops
    reuse it instead of decoding the JPEG again. release() drops it; later
    calls read the file again (same pixels)."""

    def __init__(self, path, image):
        self.path, self.image = path, image

    def __call__(self):
        image = self.image
        return image if image is not None else _image_loader(self.path)()

    def release(self):
        self.image = None


def _crop_loader(frame_load, crop_box):
    def load():
        return frame_load().crop(tuple(crop_box))

    return load


MAX_READ_ATTEMPTS = 3   # reads of a scene whose stills keep failing, before its missing stills are accepted


def needs_reading_again(record):
    """A saved stills record with a still that could not be read is read
    again on a later run (a stalled reader, a busy disk, a cut-off read are
    often fine the next time), up to MAX_READ_ATTEMPTS reads in all; after
    that the still is accepted as missing (a damaged spot in the video)
    instead of being read again on every search. Records saved before this
    rule count as one read."""
    missing = [item for item in record["frames"] if item.get("unavailable")]
    if not missing:
        return False
    if any(item["unavailable"] == frames_mod.UNAVAILABLE_REASON["cancelled"] for item in missing):
        return True  # never a real answer: the read was stopped
    attempts = record.get("readAttempts")
    return (attempts if isinstance(attempts, int) else 1) < MAX_READ_ATTEMPTS


def _is_box(value):
    return isinstance(value, list) and len(value) == 4 and all(isinstance(v, (int, float)) for v in value)


def _valid_frames_record(record):
    """{"frames": [{"index", "time", "file", "width", "height"} or
    {"index", "time", "unavailable"}]} with every field the readers use."""
    if not isinstance(record, dict) or not isinstance(record.get("frames"), list) or not record["frames"]:
        return False
    for item in record["frames"]:
        if not isinstance(item, dict) or not isinstance(item.get("index"), int):
            return False
        if not isinstance(item.get("time"), (int, float)):
            return False
        if item.get("file"):
            if not isinstance(item["file"], str) or not all(isinstance(item.get(k), int) for k in ("width", "height")):
                return False
        elif not item.get("unavailable"):
            return False
    return True


def _valid_cutouts_record(record):
    """{"frames": [{"index", "cutouts": [{"label", "score", "box", "cropBox"}]}]}."""
    if not isinstance(record, dict) or not isinstance(record.get("frames"), list):
        return False
    for entry in record["frames"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("index"), int):
            return False
        if not isinstance(entry.get("cutouts"), list):
            return False
        for cutout in entry["cutouts"]:
            if not isinstance(cutout, dict) or not _is_box(cutout.get("box")) or not _is_box(cutout.get("cropBox")):
                return False
            if not isinstance(cutout.get("score"), (int, float)) or "label" not in cutout:
                return False
    return True


class EpisodeStore:
    """Saved per-clip results of one video (one content fingerprint)."""

    def __init__(self, root, fingerprint, sample_key, detector_key):
        self.base = Path(root) / fingerprint
        self.frames_dir = self.base / f"frames-{sample_key}"
        self.cutouts_dir = self.base / f"cutouts-{detector_key}"

    def frames_record(self, clip_key):
        """The scene's saved stills record, or None when there is no whole,
        valid one: missing, empty or cut-off JSON (power cut), a still that is
        missing or not a whole JPEG. None means the stills are read again."""
        record = cache.read_json(self.frames_dir / f"{clip_key}.json")
        if not _valid_frames_record(record):
            return None
        for item in record["frames"]:
            if item.get("file") and not cache.is_complete_jpeg(self.frames_dir / item["file"]):
                return None
        return record

    def stills_need_retry(self, clip_key):
        """True when the scene's saved record has stills that could not be
        read and is still allowed another try (needs_reading_again)."""
        record = cache.read_json(self.frames_dir / f"{clip_key}.json")
        return _valid_frames_record(record) and needs_reading_again(record)

    def save_frames(self, clip_key, spec, items, attempts=1):
        """items: list of (index, time, array_or_None, reason). attempts: how
        many times this scene's stills have now been read (see
        needs_reading_again)."""
        from PIL import Image

        frames = []
        for index, time_value, array, reason in items:
            if array is None:
                frames.append({"index": index, "time": time_value, "unavailable": reason})
                continue
            name = f"{clip_key}_{index}.jpg"
            buffer = io.BytesIO()
            Image.fromarray(array).save(buffer, format="JPEG", quality=JPEG_QUALITY)
            cache.atomic_write_bytes(self.frames_dir / name, buffer.getvalue())
            frames.append({"index": index, "time": time_value, "file": name,
                           "width": int(array.shape[1]), "height": int(array.shape[0])})
        record = {"start": spec.start, "end": spec.end, "frames": frames}
        if any(item.get("unavailable") for item in frames):
            record["readAttempts"] = int(attempts)
        cache.atomic_write_json(self.frames_dir / f"{clip_key}.json", record)
        return record

    def cutouts_record(self, clip_key, frames_record=None):
        """The scene's saved heads, or None when there is no whole, valid
        record (the head finder runs again). With frames_record, the heads
        must also cover exactly the stills that record has."""
        record = cache.read_json(self.cutouts_dir / f"{clip_key}.json")
        if not _valid_cutouts_record(record):
            return None
        if frames_record is not None:
            stills = {item["index"] for item in frames_record["frames"] if item.get("file")}
            if {entry["index"] for entry in record["frames"]} != stills:
                return None
        return record

    def save_cutouts(self, clip_key, record):
        cache.atomic_write_json(self.cutouts_dir / f"{clip_key}.json", record)

    def forget_cutouts(self, clip_key):
        cache.remove_file(self.cutouts_dir / f"{clip_key}.json")

    def frame_views(self, record, held=None):
        """held: optional {frame index: _HeldImage} of stills already decoded."""
        views = []
        for item in record["frames"]:
            if item.get("file"):
                path = self.frames_dir / item["file"]
                load = (held or {}).get(item["index"]) or _image_loader(path)
                views.append(FrameView(item["index"], item["time"], item["width"], item["height"],
                                       load=load, path=str(path)))
        return views


def numbers_path(folder, clip_key):
    return Path(folder) / f"{clip_key}.npz"


def save_numbers(path, numbers):
    """Plain arrays plus a JSON meta blob stored as bytes; no pickle."""
    payload = {f"a_{name}": np.asarray(value) for name, value in numbers.arrays.items()}
    payload["meta_json"] = np.frombuffer(json.dumps(numbers.meta).encode("utf-8"), dtype=np.uint8)
    buffer = io.BytesIO()
    np.savez(buffer, **payload)
    cache.atomic_write_bytes(path, buffer.getvalue())


def load_numbers(path):
    """Saved numbers, or None when the file is missing or damaged. A power cut
    can leave it empty (numpy: "No data left in file"), cut short or zeroed
    (a broken zip); every such failure means "describe this scene again",
    never an error that stops the job."""
    try:
        with np.load(path, allow_pickle=False) as data:
            arrays = {name[2:]: data[name] for name in data.files if name.startswith("a_")}
            meta = json.loads(bytes(data["meta_json"]).decode("utf-8")) if "meta_json" in data.files else {}
    except Exception:  # noqa: BLE001 - EOFError, zipfile.BadZipFile, zlib.error, OSError, ValueError...
        return None
    if not isinstance(meta, dict):
        return None
    return ClipNumbers(arrays=arrays, meta=meta)


@dataclass
class SearchSettings:
    matcher: str = "colour-standin"
    matcher_settings: Dict[str, Any] = field(default_factory=dict)
    detector: str = "person"
    positions: tuple = frames_mod.DEFAULT_POSITIONS
    frame_height: int = frames_mod.DEFAULT_FRAME_HEIGHT
    device: str = "auto"
    workers: int = frames_mod.DEFAULT_WORKERS
    root: Optional[str] = None


class Engine:
    """Holds the matcher, the lazily loaded detector and the cache keys for
    one run. Used by both the search job and the scoring command."""

    def __init__(self, settings, cancel=None, log=lambda message: None, detector_factory=None):
        self.settings = settings
        self.cancel = cancel or CancelToken()
        self.log = log
        self.root = Path(settings.root) if settings.root else cache.default_root()
        positions = [float(p) for p in settings.positions]
        frames_mod.sample_times(0.0, 1.0, positions)  # validates
        self.positions = positions
        self.sample_key = cache.settings_key({"positions": positions, "height": int(settings.frame_height)})
        self.cut_settings = detector_mod.cutting_settings(settings.detector)
        self.detector_key = cache.settings_key(self.sample_key, self.cut_settings)
        device = "cpu" if settings.device == "cpu" else "gpu"
        from amv_audio.config import STATE_DIR

        self.ctx = MatcherContext(device=device, models_dir=detector_mod.models_root() / "models",
                                  state_dir=STATE_DIR, cancelled=self.cancel.cancelled, log=log)
        self.matcher = create_matcher(settings.matcher, settings.matcher_settings, self.ctx)
        self.numbers_key = cache.settings_key(self.detector_key, self.matcher.name, self.matcher.version,
                                              self.matcher.cache_settings())
        self._detector = None
        self._detector_lock = threading.Lock()
        self._pool = None
        self._detector_is_injected = detector_factory is not None
        self.stills_decoder_used = None  # "gpu", "cpu" or "gpu-then-cpu" once stills were read this run
        self._detector_factory = detector_factory or (
            lambda: detector_mod.create_detector(settings.detector, settings.device, log=log))
        self.created = time.perf_counter()
        self.timings = {"frames": 0.0, "detect": 0.0, "describe": 0.0, "score": 0.0}
        self.spans = {}
        self.counts = {"framesRead": 0, "framesUnavailable": 0, "framesFromCache": 0, "detectorRuns": 0,
                       "numbersComputed": 0, "numbersFromCache": 0, "scoreBatches": 0, "clipsSentToMatcher": 0}

    @property
    def providers(self):
        return list(getattr(self._detector, "providers", []) or [])

    def detector(self):
        with self._detector_lock:
            if self._detector is None:
                self._detector = self._detector_factory()
                self.log(f"Character detector loaded ({self.settings.detector}) on {', '.join(self.providers) or 'cpu'}.")
                if self.settings.device != "cpu" and "CUDAExecutionProvider" not in self.providers:
                    self.log("GPU was requested but onnxruntime could not use CUDA here; the detector runs on the CPU.")
        return self._detector

    def devices(self):
        """What each model REALLY ran on ("gpu" / "cpu"), from the providers
        its session got; None for a model this run never loaded. Plus the
        GPU library files loaded in this process, as proof."""
        from . import gpu_runtime

        detector = None
        if self._detector is not None:
            detector = getattr(self._detector, "device", None) or gpu_runtime.session_device(self.providers)
        matcher = getattr(self.matcher, "device", None)
        prepared = gpu_runtime._state.get("prepared") or {}
        return {"detector": detector, "matcher": matcher, "stills": self.stills_decoder_used,
                "gpuRoom": gpu_runtime._state.get("room"), "gpuRuntime": prepared.get("route"),
                "gpuRuntimeFolder": prepared.get("folder"), "gpuLibraries": gpu_runtime.loaded_gpu_libraries()}

    def check(self):
        if self.cancel.cancelled():
            raise Cancelled()

    def numbers_dir(self, fingerprint):
        return self.root / fingerprint / f"numbers-{self.matcher.name}-{self.numbers_key}"

    def scores_file(self, fingerprint, reference_key):
        folder = f"scores-{self.matcher.name}-{self.numbers_key}-r{SCORE_RULES}"
        return self.root / fingerprint / folder / f"{reference_key}.jsonl"

    def model_specs(self):
        """Every model file this run needs (detector first, then the matcher's)."""
        specs = [] if self._detector_is_injected else [detector_mod.detector_spec(self.settings.detector)]
        return specs + list(self.matcher.model_specs())

    def ensure_models(self, progress=None, specs=None):
        """Download any missing model file before work starts, so the first run
        can show "getting ready" with a percentage. progress(received, total)
        counts bytes over all missing files. specs: the files to check (default:
        every model this run needs). Returns how many were fetched."""
        root = detector_mod.models_root()
        wanted = self.model_specs() if specs is None else list(specs)
        missing = [spec for spec in wanted if not detector_mod.model_present(spec, root)]
        total = sum(spec.size for spec in missing)
        done = 0
        for spec in missing:
            self.check()

            def report(received, _size, base=done):
                if progress:
                    progress(base + received, total)

            detector_mod.ensure_model(spec, root=root, progress=report)
            done += spec.size
        return len(missing)

    def still_path(self, source, clip_key, frame_index):
        """The saved JPEG of one sampled still (it may not exist when that still
        could not be read). Tiles show it as their picture."""
        return str(self.store(source).frames_dir / f"{clip_key}_{int(frame_index)}.jpg")

    def probe(self, source):
        if not source.fingerprint:
            source.fingerprint = cache.content_fingerprint(source.path)
        if not source.info:
            source.info = frames_mod.probe_video(source.path)
        return source

    def store(self, source):
        return EpisodeStore(self.root, source.fingerprint, self.sample_key, self.detector_key)

    # -- clip preparation -------------------------------------------------

    def _mark(self, stage, started, ended):
        """Busy time per stage plus the span (first start, last end) since the
        engine was made; with stages overlapping, spans show the wall clock."""
        self.timings[stage] += ended - started
        span = self.spans.setdefault(stage, [round(started - self.created, 3), 0.0])
        span[1] = round(ended - self.created, 3)

    def _detect_pool(self):
        if self._pool is None:
            from concurrent.futures import ThreadPoolExecutor

            self._pool = ThreadPoolExecutor(max_workers=DETECT_PREP_WORKERS, thread_name_prefix="charsearch-detect-prep")
        return self._pool

    def _detect_clips(self, store, items):
        """items: [(clip_key, frame_record)] without saved cutouts. Runs the
        detector over all their frames, batch_size frames per model call,
        saves each clip's cutouts and returns (records, held stills) in order;
        held stills are {frame index: _HeldImage} per clip, for the matcher."""
        started = time.perf_counter()
        detector = self.detector()
        views = [store.frame_views(record) for _spec, record in items]
        flat = [view for clip_views in views for view in clip_views]
        if hasattr(detector, "detect_prepared"):
            def load(view):
                image = view.image()
                return detector.prepare_input(image), image.size, image

            loaded = list(self._detect_pool().map(load, flat))
            self.check()
            found = detector.detect_prepared([item[0] for item in loaded], [item[1] for item in loaded])
            sizes = [item[1] for item in loaded]
            images = [item[2] for item in loaded]
        else:  # a stand-in detector with only detect()
            found, sizes, images = [], [], []
            for view in flat:
                self.check()
                image = view.image()
                found.append(detector.detect(image))
                sizes.append(image.size)
                images.append(image)
        self.counts["detectorRuns"] += len(flat)
        records, helds, position = [], [], 0
        for (clip_key, _record), clip_views in zip(items, views):
            per_frame = []
            held = {}
            for view in clip_views:
                held[view.index] = _HeldImage(view.path, images[position])
                per_frame.append({"index": view.index, "cutouts": detector_mod.cutout_boxes(
                    found[position], sizes[position], self.cut_settings["padding"], self.cut_settings["minSide"])})
                position += 1
            record = {"frames": per_frame}
            store.save_cutouts(clip_key, record)
            # Numbers saved for this scene's earlier heads (if any) no longer
            # line up with these; they are described again.
            cache.remove_file(numbers_path(self.numbers_dir(store.base.name), clip_key))
            records.append(record)
            helds.append(held)
        self._mark("detect", started, time.perf_counter())
        return records, helds

    def _clip_view(self, store, spec, frame_record, cutout_record, source="clip", held=None):
        frame_views = store.frame_views(frame_record, held)
        by_index = {view.index: view for view in frame_views}
        cutouts = []
        for entry in cutout_record["frames"]:
            frame = by_index.get(entry["index"])
            if frame is None:
                continue
            for number, item in enumerate(entry["cutouts"]):
                cutouts.append(CutoutView(entry["index"], number, item["label"], item["score"], item["box"],
                                          item["cropBox"], load=_crop_loader(frame.load, item["cropBox"])))
        unavailable = [{"index": item["index"], "time": item["time"], "reason": item["unavailable"]}
                       for item in frame_record["frames"] if item.get("unavailable")]
        return ClipView(spec.key, spec.clip_id, spec.start, spec.end, frame_views, cutouts,
                        source=source, unavailable=unavailable)

    def _attach_numbers(self, fingerprint, views):
        if not self.matcher.keeps_numbers or not views:
            return
        folder = self.numbers_dir(fingerprint)
        missing = []
        for view in views:
            numbers = load_numbers(numbers_path(folder, view.key))
            if numbers is None:
                missing.append(view)
            else:
                view.numbers = numbers
                self.counts["numbersFromCache"] += 1
        size = max(1, int(self.matcher.describe_batch_size))
        for offset in range(0, len(missing), size):
            self.check()
            batch = missing[offset:offset + size]
            started = time.perf_counter()
            results = self.matcher.describe_many(batch)
            self._mark("describe", started, time.perf_counter())
            for view, numbers in zip(batch, results):
                save_numbers(numbers_path(folder, view.key), numbers)
                view.numbers = numbers
                self.counts["numbersComputed"] += 1

    def _read_stage(self, source, store, specs, size, put, on_progress, stop):
        """Stage 1: (spec, frame record) per clip, saved ones first, then the
        rest as the frame reader (software decode, see frames.py) finishes them.
        on_progress() is called (on this stage's thread) each time a clip's
        stills are ready, saved or newly read."""
        to_read = []
        reads_before = {}  # clip key -> how many times its stills were read already
        for spec in specs:
            self.check()
            record = store.frames_record(spec.key)
            if record is None or needs_reading_again(record):
                if record is not None:
                    attempts = record.get("readAttempts")
                    reads_before[spec.key] = attempts if isinstance(attempts, int) else 1
                to_read.append(spec)
                continue
            self.counts["framesFromCache"] += len(record["frames"])
            put((spec, record))
            if on_progress:
                on_progress()
        if not to_read:
            return
        targets, wanted = [], {}
        for number, spec in enumerate(to_read):
            times = frames_mod.sample_times(spec.start, spec.end, self.positions)
            wanted[number] = {"spec": spec, "items": {}, "count": len(times)}
            for index, time_value in enumerate(times):
                targets.append((time_value, (number, index)))
        started = time.perf_counter()
        decoder = {"hardware": self.stills_on_card(source.info.get("codec"))}
        self.stills_decoder_used = "gpu" if decoder["hardware"] else "cpu"
        # The reader also stops when the consumer has gone (stop), so no
        # ffmpeg keeps running for a search that ended early.
        reader = frames_mod.read_frames(source.path, targets, source.info, size, workers=self.settings.workers,
                                        cancelled=lambda: self.cancel.cancelled() or stop.is_set(),
                                        processes=self.cancel.processes, decoder=decoder, log=self.log)
        try:
            for time_value, tags, array, reason in reader:
                self.check()
                for number, index in tags:
                    entry = wanted.get(number)
                    if entry is None:
                        continue
                    entry["items"][index] = (index, time_value, array, reason)
                    if array is None:
                        self.counts["framesUnavailable"] += 1
                    else:
                        self.counts["framesRead"] += 1
                    if len(entry["items"]) == entry["count"]:
                        items = [entry["items"][i] for i in sorted(entry["items"])]
                        # Drop the decoded stills once saved: kept here they
                        # added about 8 MB per scene (three 720p pictures), so
                        # a job grew by about 3 GB over one episode.
                        del wanted[number]
                        if any(item[2] is None and item[3] == frames_mod.UNAVAILABLE_REASON["cancelled"] for item in items):
                            continue  # a stopped read is no answer: nothing is saved, the next run reads it
                        key = entry["spec"].key
                        retried = key in reads_before
                        record = store.save_frames(key, entry["spec"], items, attempts=reads_before.get(key, 0) + 1)
                        del items
                        # Stills read again (none were saved, the saved ones
                        # were damaged, or some had failed): heads found on the
                        # old ones are found again.
                        store.forget_cutouts(key)
                        if retried:
                            # The head gallery lists heads per still: made again on next opening.
                            for path in store.base.glob("gallery-*.json"):
                                cache.remove_file(path)
                        self._mark("frames", started, time.perf_counter())
                        put((entry["spec"], record))
                        started = time.perf_counter()
                        if on_progress:
                            on_progress()
        finally:
            reader.close()
            if decoder.get("fellBack"):
                self.stills_decoder_used = "gpu-then-cpu"
        self.check()

    def stills_on_card(self, codec):
        """Decode stills on the graphics card's video decoder (frames.py
        chunk_command) only for codecs where it measured faster (see
        STILLS_ON_CARD_CODECS), only on the graphics card route, on a card new
        enough for it (GTX 16 / RTX 20 and later, the same rule as the
        models), and when the decoders fit next to the models
        (gpu_runtime.decoders_fit). Processor-only PCs and the processor
        setting keep software decoding.
        The development switch ULTIMATE_AMV_CHARSEARCH_STILLS_DECODER=cpu
        forces software decoding for comparisons."""
        import os

        from . import gpu_runtime

        if self.settings.device == "cpu" or codec not in STILLS_ON_CARD_CODECS:
            return False
        if os.environ.get(STILLS_DECODER_ENV, "").strip().lower() == "cpu":
            return False
        try:
            from amv_audio.cuda_card import compute_capability

            capability = compute_capability()
        except Exception:  # noqa: BLE001 - no readable NVIDIA card: software decoding
            return False
        if capability is None or gpu_runtime.card_too_old():
            return False
        return gpu_runtime.decoders_fit(max(1, int(self.settings.workers)), self.log)

    def _detect_stage(self, store, frames_stage, put):
        """Stage 2: a ClipView with cutouts per clip. Clips without saved
        cutouts are gathered until a full detector batch of frames is waiting
        (or nothing more is ready), then detected together. Order is kept."""
        pending = []  # [spec, frame record, cutout record or None, held stills or None]
        batch = None

        def flush():
            todo = [entry for entry in pending if entry[2] is None]
            if todo:
                records, helds = self._detect_clips(store, [(entry[0].key, entry[1]) for entry in todo])
                for entry, record, held in zip(todo, records, helds):
                    entry[2], entry[3] = record, held
            for spec, frame_record, cutout_record, held in pending:
                put(self._clip_view(store, spec, frame_record, cutout_record, held=held))
            pending.clear()

        while True:
            waiting = sum(len(entry[1]["frames"]) for entry in pending if entry[2] is None)
            # With clips waiting to be detected, give the reader a moment to
            # fill the batch: a few full model calls cost less than many small ones.
            if not pending:
                item = frames_stage.get()
            elif waiting:
                item = frames_stage.get(wait=DETECT_BATCH_WAIT)
            else:
                item = frames_stage.get(block=False)
            if item is _Stage.EMPTY:
                flush()
                continue
            if item is _Stage.END:
                flush()
                return
            spec, frame_record = item
            saved = store.cutouts_record(spec.key, frame_record)
            pending.append([spec, frame_record, saved, None])
            if saved is not None:
                if len(pending) == 1:
                    flush()  # nothing to detect ahead of it: pass it straight on
                continue
            if batch is None:
                batch = max(1, int(getattr(self.detector(), "batch_size", 1)))
            if waiting + len(frame_record["frames"]) >= batch:
                flush()

    def prepare(self, source, specs=None, on_progress=None):
        """Yield a ready ClipView (frames, cutouts, numbers) for each wanted
        clip of one video, as soon as it is ready. Saved stages are reused.

        Three stages overlap: reading stills (thread), finding characters
        (thread) and the matcher's numbers (here). On the GPU this keeps the
        card fed while the processor reads and prepares the next pictures.
        Results are the same as running the stages one after another."""
        self.probe(source)
        store = self.store(source)
        specs = list(source.clips if specs is None else specs)
        size = frames_mod.output_size(source.info["width"] or 1280, source.info["height"] or 720,
                                      self.settings.frame_height)
        batch = max(1, int(self.matcher.describe_batch_size)) if self.matcher.keeps_numbers else 1
        stop = threading.Event()
        frames_stage = _Stage("charsearch-frames", stop,
                              lambda put: self._read_stage(source, store, specs, size, put, on_progress, stop))
        # Views waiting for the matcher hold decoded stills, so that queue is short.
        views_stage = _Stage("charsearch-detect", stop, lambda put: self._detect_stage(store, frames_stage, put),
                             maxsize=VIEW_QUEUE)
        pending = []

        def numbered():
            self.check()
            ready = list(pending)
            pending.clear()
            self._attach_numbers(source.fingerprint, ready)
            for view in ready:  # the matcher is done with the decoded stills
                for frame in view.frames:
                    if isinstance(frame.load, _HeldImage):
                        frame.load.release()
            return ready

        finished = False
        try:
            while True:
                item = views_stage.get(block=not pending)
                if item is _Stage.EMPTY or item is _Stage.END:
                    if pending:
                        yield from numbered()
                    if item is _Stage.END:
                        finished = True
                        return
                    continue
                pending.append(item)
                if len(pending) >= batch:
                    yield from numbered()
        finally:
            stop.set()
            frames_stage.join()
            views_stage.join()
            if not finished:
                # Stopped early (cancel, error, or the caller stopped reading):
                # the reading stage runs ahead on its own thread, so make sure
                # none of its ffmpeg readers outlives the search.
                self._kill_readers()

    def _kill_readers(self):
        for process in list(self.cancel.processes):
            try:
                if process.poll() is None:
                    process.kill()
                process.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def reference_numbers_path(self, path):
        """Where a reference picture's heads and fingerprints are kept, so a
        card with many pictures does not run the head finder again on every
        search. Keyed by the picture's content and the run's settings."""
        return self.root / "references" / f"{cache.content_fingerprint(path)}-{self.numbers_key}.npz"

    def image_reference(self, path):
        """A reference picture as a ClipView with one frame. Its heads and
        fingerprints are saved after the first use (see reference_numbers_path)."""
        from PIL import Image

        saved_path = self.reference_numbers_path(path) if self.matcher.keeps_numbers else None
        saved = load_numbers(saved_path) if saved_path is not None and saved_path.is_file() else None
        if saved is not None and saved.meta.get("cutouts") and saved.meta.get("size"):
            width, height = saved.meta["size"]
            held = {}

            def load_saved():
                if "image" not in held:
                    with Image.open(path) as opened:
                        image = opened.convert("RGB")
                    if height != image.height:
                        image = image.resize((max(1, round(image.width * height / image.height)), height),
                                             Image.BICUBIC)
                    held["image"] = image
                return held["image"].copy()

            frame = FrameView(0, 0.0, width, height, load=load_saved, path=str(path))
            cutouts = [CutoutView(0, n, c["label"], c["score"], c["box"], c["cropBox"],
                                  load=_crop_loader(load_saved, c["cropBox"]))
                       for n, c in enumerate(saved.meta["cutouts"])]
            view = ClipView(cache.short_stable_id([str(path), "image"]), str(path), 0.0, 0.0, [frame], cutouts,
                            source="image")
            view.numbers = ClipNumbers(arrays=saved.arrays,
                                       meta={k: v for k, v in saved.meta.items() if k not in ("cutouts", "size")})
            return view

        with Image.open(path) as opened:
            image = opened.convert("RGB")
        height = min(int(self.settings.frame_height), image.height)
        if height != image.height:
            image = image.resize((max(1, round(image.width * height / image.height)), height), Image.BICUBIC)

        def load():
            return image.copy()

        frame = FrameView(0, 0.0, image.width, image.height, load=load, path=str(path))
        found = detector_mod.cutout_boxes(self.detector().detect(image), image.size,
                                          self.cut_settings["padding"], self.cut_settings["minSide"])
        if not found:
            # Never compared as a whole picture: that matched almost everything.
            raise NoCharacterInReference(path)
        cutouts = [CutoutView(0, n, c["label"], c["score"], c["box"], c["cropBox"], load=_crop_loader(load, c["cropBox"]))
                   for n, c in enumerate(found)]
        view = ClipView(cache.short_stable_id([str(path), "image"]), str(path), 0.0, 0.0, [frame], cutouts, source="image")
        if self.matcher.keeps_numbers:
            view.numbers = self.matcher.describe_many([view])[0]
            try:
                meta = dict(view.numbers.meta, size=[image.width, image.height],
                            cutouts=[{k: c[k] for k in ("label", "score", "box", "cropBox")} for c in found])
                saved_path.parent.mkdir(parents=True, exist_ok=True)
                save_numbers(saved_path, ClipNumbers(arrays=view.numbers.arrays, meta=meta))
            except (OSError, TypeError, ValueError) as error:
                self.log(f"Could not save a reference picture's fingerprints ({error}); it is recomputed next time.")
        return view

    def reference_view(self, path):
        """(ClipView, key entry) for one card picture. A head picked from a
        scan (it has a head record, see HEAD_RECORD_SUFFIX) is used as the
        head it is: no head finder runs on it. Any other picture goes through
        image_reference (raises NoCharacterInReference when no head is found).
        The key entry names what the reference really is, for the saved
        scores' file name."""
        record = read_head_record(path)
        if record is not None:
            return self.head_reference(path, record)
        return self.image_reference(path), f"image:{cache.content_fingerprint(path)}"

    def saved_head_numbers(self, record):
        """(numbers with one row, episode fingerprint, clip key) of a picked
        head, read from the scan's saved files; None when they do not match
        this run's settings (another still height, head finder or matcher) or
        are gone, or the head is not where the record says."""
        if not self.matcher.keeps_numbers:
            return None
        still = Path(record["still"])
        frames_dir = still.parent
        base = frames_dir.parent
        if frames_dir.name != f"frames-{self.sample_key}" or not _same_folder(base.parent, self.root):
            return None
        clip_key, _, frame_text = still.stem.rpartition("_")
        if not clip_key or frame_text != str(record["frame"]):
            return None
        cutouts = cache.read_json(base / f"cutouts-{self.detector_key}" / f"{clip_key}.json")
        entry = next((item for item in (cutouts or {}).get("frames", []) if item.get("index") == record["frame"]), None)
        found = (entry or {}).get("cutouts") or []
        if record["cutout"] >= len(found) or [int(v) for v in found[record["cutout"]].get("cropBox") or []] != record["cropBox"]:
            return None
        numbers = load_numbers(numbers_path(self.numbers_dir(base.name), clip_key))
        if numbers is None:
            return None
        rows = numbers.meta.get("rows") or []
        number = next((n for n, row in enumerate(rows)
                       if len(row) >= 2 and row[0] == record["frame"] and row[1] == record["cutout"]), None)
        if number is None:
            return None
        arrays = {name: np.asarray(values)[number:number + 1] for name, values in numbers.arrays.items()}
        if any(len(values) != 1 for values in arrays.values()):
            return None
        meta = dict(numbers.meta, rows=[[0, 0, *rows[number][2:]]])
        return ClipNumbers(arrays=arrays, meta=meta), base.name, clip_key

    def head_reference(self, path, record):
        """A picked head as a reference: the saved picture is one whole head
        (one frame, one cut-out covering it), never searched for a head again.
        Its fingerprint is the one the scan saved for that head, so it scores
        exactly like that head; when that is not available (the scan was made
        with other settings or is gone) the picture itself is described as
        that one head."""
        from PIL import Image

        with Image.open(path) as opened:
            width, height = opened.size
        held = {}

        def load():
            if "image" not in held:
                with Image.open(path) as opened:
                    held["image"] = opened.convert("RGB")
            return held["image"].copy()

        whole = [0, 0, width, height]
        frame = FrameView(0, 0.0, width, height, load=load, path=str(path))
        cutout = CutoutView(0, 0, "head", 1.0, list(whole), list(whole), load=load)
        view = ClipView(cache.short_stable_id([str(path), "head"]), str(path), 0.0, 0.0, [frame], [cutout],
                        source="image")
        saved = self.saved_head_numbers(record)
        if saved is not None:
            view.numbers, fingerprint, clip_key = saved
            return view, f"head:{fingerprint}:{clip_key}:{record['frame']}:{record['cutout']}"
        entry = f"head-picture:{cache.content_fingerprint(path)}"
        if self.matcher.keeps_numbers:
            saved_path = self.root / "references" / f"{cache.content_fingerprint(path)}-{self.numbers_key}-head.npz"
            numbers = load_numbers(saved_path) if saved_path.is_file() else None
            if numbers is None:
                numbers = self.matcher.describe_many([view])[0]
                try:
                    save_numbers(saved_path, numbers)
                except (OSError, TypeError, ValueError) as error:
                    self.log(f"Could not save a picked head's fingerprint ({error}); it is recomputed next time.")
            view.numbers = numbers
        return view, entry

    @staticmethod
    def reference_key(entries):
        """entries: "clip:<fingerprint>:<clipKey>" or "image:<fingerprint>"
        strings, one per reference. Order does not matter."""
        return cache.settings_key(sorted(entries))

    # -- scoring ----------------------------------------------------------

    def score_views(self, reference, views):
        """Score clips in matcher-sized batches; yields (view, ClipScore).

        The ONE place clips are handed to a matcher: the search job and both
        scoring commands go through here, so a web matcher packs clips into
        requests the same way in a scoring run as in a real search.
        DailyLimitReached and SearchCancelled stop the run and are re-raised
        (answers already yielded stay valid); any other failure fails only
        its batch.

        A clip in which the detector found no character is never handed to the
        matcher and always scores 0: compared as whole pictures, such clips
        matched almost any reference (114 of 468 scenes on a full episode)."""
        size = max(1, int(self.matcher.score_batch_size))
        judged = []
        for view in views:
            if view.cutouts:
                judged.append(view)
            else:
                yield view, ClipScore(0.0, detail={"reason": "no character found"})
        views = judged
        for offset in range(0, len(views), size):
            batch = views[offset:offset + size]
            self.counts["scoreBatches"] += 1
            self.counts["clipsSentToMatcher"] += len(batch)
            started = time.perf_counter()
            try:
                results = list(self.matcher.score(reference, batch))
                if len(results) != len(batch):
                    raise RuntimeError(f"Matcher returned {len(results)} scores for {len(batch)} clips.")
            except (DailyLimitReached, SearchCancelled):
                raise
            except Exception as error:  # noqa: BLE001 - one batch fails, the search goes on
                results = [ClipScore(None, error=f"{type(error).__name__}: {error}") for _ in batch]
            self.timings["score"] += time.perf_counter() - started
            for view, result in zip(batch, results):
                if result.score is not None:
                    result.score = max(0.0, min(1.0, float(result.score)))
                yield view, result

    def close(self):
        try:
            self.matcher.close()
        except Exception:  # noqa: BLE001
            pass
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None


def clip_line(search_id, view, result, cached=False, is_reference=False):
    """The one result line per clip (see the hand-off for the shape)."""
    best = None
    if result.score is not None and result.frame is not None:
        frame = next((f for f in view.frames if f.index == result.frame), None)
        cutout = None
        if result.cutout is not None:
            cutout = next((c for c in view.cutouts if c.frame_index == result.frame and c.index == result.cutout), None)
        best = {"frame": result.frame, "time": frame.time if frame else None,
                "cutout": result.cutout, "box": cutout.box if cutout else None}
    counts = {}
    for cutout in view.cutouts:
        counts[cutout.frame_index] = counts.get(cutout.frame_index, 0) + 1
    cutout_counts = [counts.get(frame.index, 0) for frame in view.frames]
    if result.error:
        status = "error"
    elif not view.cutouts:
        status = "no-character"
    else:
        status = "scored"
    return {
        "type": "clip", "searchId": search_id, "clipId": view.clip_id, "start": view.start, "end": view.end,
        "score": None if result.score is None else round(result.score, 6), "status": status, "best": best,
        "cutoutCounts": cutout_counts, "unavailableFrames": view.unavailable, "cached": cached,
        "isReference": is_reference, "detail": result.detail or {}, "error": result.error,
    }


class ScoreLog:
    """Saved scores for one (video, matcher settings, reference): JSON lines,
    one per clip, appended as scored. The last line for a clip wins."""

    def __init__(self, path):
        self.path = Path(path)
        self.saved = {}
        # A hard kill or power cut can leave the last line cut short, or the
        # end of the file as zero bytes: the next line must start on a line
        # of its own, or it would be glued to the broken one and lost too.
        self._start_new_line = False
        try:
            data = self.path.read_bytes()
        except OSError:
            data = b""
        self._start_new_line = bool(data) and not data.endswith(b"\n")
        for raw in data.decode("utf-8", "replace").splitlines():
            try:
                item = json.loads(raw)
            except ValueError:
                continue  # a line cut short (hard kill) or zeroed (power cut): that scene is scored again
            if isinstance(item, dict) and item.get("clipKey") and item.get("error") is None:
                self.saved[item["clipKey"]] = item

    def append(self, clip_key, line):
        if line.get("error"):
            return  # errors are retried next time, never saved
        item = dict(line)
        item["clipKey"] = clip_key
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as handle:
            if self._start_new_line:
                handle.write("\n")
                self._start_new_line = False
            handle.write(json.dumps(item) + "\n")
        self.saved[clip_key] = item
