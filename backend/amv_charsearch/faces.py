"""The "no face visible" check for Character Search.

A head with no face in it (the back of a head, a face hidden behind a hand)
is NOT junk: it still matches character cards exactly as before. The flag
changes one thing only: "Only these characters" ignores such heads when
deciding whether someone else is in the shot.

How, from the junk-filter experiment (report:
experiments/character-search/results/junk-filter-2026-11-15/report.txt):
the DeepGHS anime face finder runs on each WHOLE saved still, not on the head
cut-out (on the cut-out it wrongly set aside 11 usable faces on one episode,
against 0 for the whole still). A head "has a face" when a face box at
confidence CUTOFF or more has its centre inside the head box.

It runs over the stills a scan already saved, once per episode (the "faces"
job: right after a new scan, or as a one-time catch-up for episodes scanned
before this check existed). Results sit next to the scan:

  <scan folder>/faces-<facesKey>/<clipKey>.json   one per scene
      {"version": 1, "clip": clipKey,
       "frames": [{"index": still number, "faces": [[x0, y0, x1, y1, confidence], ...]}],
       "heads":  [{"frame", "cutout", "box", "face": true | false, "faceScore"}]}
  <scan folder>/faces-<facesKey>/done.json        written last, once every scene has its file
      {"version", "clips": digest of the episode's scene list, "scenes", "stills", "seconds", "device"}

Faces are kept down to FLOOR so the cutoff can change later without running
the model again. Every file is written to a temporary name, forced to disk
and renamed, so a power cut leaves either nothing or a complete file; a file
that does not read back as valid is simply done again.

Scene lines (jobs.app_clip_line) get each head's flag only once done.json
matches the episode's scene list, so "Only" never mixes checked and
unchecked scenes of one episode:
  detail.heads[i].face       true = a face was seen, false = no face visible;
                             absent = this episode is not checked yet
  detail.heads[i].faceScore  the best face confidence inside the head box (0 when none)
"""

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import cache, detector as detector_mod

DETECTOR = "face"
CUTOFF = 0.30        # the experiment's cutoff (the model's own published best is 0.307)
FLOOR = 0.05         # faces are saved down to this confidence
IOU = 0.7            # overlapping face boxes merge above this (imgutils default)
VERSION = 1
GROUP_STILLS = 48    # stills per step; results are saved and Cancel is checked between steps
PREP_WORKERS = 4     # threads decoding and resizing stills while the model runs
DONE_FILE = "done.json"


def settings():
    """Everything that changes what is saved; part of the folder name."""
    spec = detector_mod.detector_spec(DETECTOR)
    return {"model": spec.url, "sha256": spec.sha256, "floor": FLOOR, "iou": IOU, "input": "whole-still",
            "version": VERSION}


def faces_dir(scan_folder, sample_key):
    """Where one episode's face check is saved (scan_folder: the episode's
    folder under the cache root; sample_key: which stills were saved)."""
    return Path(scan_folder) / f"faces-{cache.settings_key(sample_key, settings())}"


def clips_digest(clip_keys):
    return cache.short_stable_id([*sorted(clip_keys), "charsearch-faces"])


def face_score(box, faces):
    """The best confidence of a face whose centre lies inside the head box."""
    if not box:
        return 0.0
    x0, y0, x1, y1 = box
    best = 0.0
    for fx0, fy0, fx1, fy1, confidence in faces:
        cx, cy = (fx0 + fx1) / 2, (fy0 + fy1) / 2
        if x0 <= cx <= x1 and y0 <= cy <= y1 and confidence > best:
            best = float(confidence)
    return best


def has_face(score):
    return score >= CUTOFF


def read_clip(folder, clip_key):
    """{still number: faces} from a scene's saved result, or None when there
    is no complete, valid file for it."""
    record = cache.read_json(Path(folder) / f"{clip_key}.json")
    if not isinstance(record, dict) or record.get("version") != VERSION or record.get("clip") != clip_key:
        return None
    try:
        return {int(item["index"]): [[float(value) for value in face[:5]] for face in item["faces"]]
                for item in record["frames"]}
    except (KeyError, TypeError, ValueError):
        return None


def read_done(folder, clip_keys, store=None):
    """The finished marker, or None unless it matches this scene list. With
    store (the face check job itself), every scene that has saved stills must
    also still have a whole result file; a damaged one means "not done" and
    the job checks that scene again."""
    marker = cache.read_json(Path(folder) / DONE_FILE)
    if not (isinstance(marker, dict) and marker.get("version") == VERSION
            and marker.get("clips") == clips_digest(clip_keys)):
        return None
    if store is not None:
        for key in clip_keys:
            if read_clip(folder, key) is None and store.frames_record(key) is not None:
                return None
    return marker


def head_flags(cutout_record, frames):
    """Each saved head's flag, for readers of the saved files (the scene
    lines compute the same thing from the saved faces)."""
    by_frame = {item["index"]: item["faces"] for item in frames}
    heads = []
    for entry in (cutout_record or {}).get("frames", []):
        faces = by_frame.get(entry.get("index"))
        if faces is None:
            continue
        for number, cutout in enumerate(entry.get("cutouts") or []):
            score = face_score(cutout.get("box"), faces)
            heads.append({"frame": entry["index"], "cutout": number, "box": cutout.get("box"),
                          "face": has_face(score), "faceScore": round(score, 4)})
    return heads


class EpisodeFaces:
    """One episode's saved face check, for adding each head's flag to scene lines."""

    def __init__(self, folder, clip_keys):
        self.folder = Path(folder)
        self.done = read_done(self.folder, clip_keys) is not None
        self._clips = {}

    def apply(self, clip_key, heads):
        """A copy of heads with "face" and "faceScore" on each one, or heads
        untouched when the episode is not fully checked yet."""
        if not self.done or not isinstance(heads, list):
            return heads
        if clip_key not in self._clips:
            self._clips[clip_key] = read_clip(self.folder, clip_key)
        frames = self._clips[clip_key]
        if frames is None:
            return heads
        flagged = []
        for head in heads:
            head = dict(head)
            faces = frames.get(head.get("frame"))
            if faces is not None:
                score = face_score(head.get("box"), faces)
                head["face"] = has_face(score)
                head["faceScore"] = round(score, 4)
            flagged.append(head)
        return flagged


def _load(detector, path):
    """(model input, size), or None when the still cannot be decoded (damaged
    on disk): that still is left out, so its heads simply carry no flag."""
    from PIL import Image

    try:
        with Image.open(path) as opened:
            image = opened.convert("RGB")
    except (OSError, ValueError):
        return None
    return detector.prepare_input(image), image.size


def check_episode(store, folder, clip_keys, detector, check=lambda: None, progress=None):
    """Run the face finder on every saved still of every scene that has no
    saved result yet, saving each scene's result as soon as it is known, then
    write the finished marker. Safe to stop at any point (check() raising):
    the next run starts after the last saved scene. store: the episode's
    pipeline.EpisodeStore. progress(done stills, total stills).
    Returns {"scenes", "stills", "checkedNow", "noFaceHeads", "heads", "seconds"}."""
    started = time.perf_counter()
    folder = Path(folder)
    todo, total, done = [], 0, 0
    for key in clip_keys:
        record = store.frames_record(key)
        if record is None:
            continue  # this scene has no saved stills: nothing to check, and no flags
        files = [item for item in record["frames"] if item.get("file")]
        total += len(files)
        if read_clip(folder, key) is not None:
            done += len(files)
        else:
            todo.append((key, files))
    if progress:
        progress(done, total)

    groups, group, size = [], [], 0
    for key, files in todo:
        group.append((key, files))
        size += len(files)
        if size >= GROUP_STILLS:
            groups.append(group)
            group, size = [], 0
    if group:
        groups.append(group)

    checked_now = 0
    with ThreadPoolExecutor(max_workers=PREP_WORKERS, thread_name_prefix="charsearch-faces-prep") as pool:
        def submit(part):
            return [pool.submit(_load, detector, store.frames_dir / item["file"]) for _key, files in part for item in files]

        upcoming = submit(groups[0]) if groups else []
        for number, part in enumerate(groups):
            check()
            loaded = [future.result() for future in upcoming]
            # The next step's stills decode while the model runs on these.
            upcoming = submit(groups[number + 1]) if number + 1 < len(groups) else []
            good = [item for item in loaded if item is not None]
            found_good = iter(detector.detect_prepared([item[0] for item in good], [item[1] for item in good],
                                                       confidence=FLOOR, iou=IOU) if good else [])
            found = [None if item is None else next(found_good) for item in loaded]
            position = 0
            for key, files in part:
                frames = []
                for item in files:
                    result = found[position]
                    position += 1
                    if result is None:
                        continue  # the still could not be decoded: no faces saved for it
                    faces = [[int(v) for v in box] + [round(float(score), 4)] for box, _label, score in result]
                    frames.append({"index": item["index"], "faces": faces})
                payload = {"version": VERSION, "clip": key, "frames": frames,
                           "heads": head_flags(store.cutouts_record(key), frames)}
                cache.atomic_write_json(folder / f"{key}.json", payload, durable=True)
                done += len(files)
                checked_now += len(files)
            if progress:
                progress(done, total)
        check()

    heads = no_face = 0
    for key in clip_keys:
        frames = read_clip(folder, key)
        if frames is None:
            continue
        flags = head_flags(store.cutouts_record(key), [{"index": i, "faces": f} for i, f in frames.items()])
        heads += len(flags)
        no_face += sum(1 for flag in flags if not flag["face"])
    seconds = round(time.perf_counter() - started, 2)
    cache.atomic_write_json(folder / DONE_FILE, {
        "version": VERSION, "clips": clips_digest(clip_keys), "scenes": len(clip_keys), "stills": total,
        "seconds": seconds, "device": getattr(detector, "device", None), "finishedAt": time.time(),
    }, durable=True)
    return {"scenes": len(clip_keys), "stills": total, "checkedNow": checked_now, "heads": heads,
            "noFaceHeads": no_face, "seconds": seconds}
