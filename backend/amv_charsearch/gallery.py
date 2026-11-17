"""The head gallery of one scanned episode: every head the scan found, so the
page can show them as a grid and the user can pick reference pictures from
the episode itself instead of pasting pictures from the web.

Built only from what the scan and the face check already saved (stills, head
boxes, fingerprints, face flags); nothing is rescanned and no picture is
made here (the page crops each head from its still when it scrolls into view).

What it adds on top of the saved heads:
- look order: the heads in an order where similar-looking heads sit next to
  each other (the leaf order of an average-linkage tree over the CCIP
  differences, with the neighbouring leaves arranged to be as alike as
  possible). There are NO named groups: on the two measured episodes, cutting
  that tree into "people" mixed lookalike characters and split others
  (build log, 2026-11-15), so the page only offers the order.
- similar: per head, the NEIGHBOURS closest heads in the episode with their
  score (the search's own scale: 0.5 is CCIP's "same character" cutoff).

Saved next to the scan, as one file:
  <scan folder>/gallery-<key>.json
      {"version", "clips": digest of the scene list, "facesDone",
       "stills": [path, ...],
       "heads": [{"scene", "clipId", "frame", "cutout", "still" (index into stills), "time",
                  "box", "cropBox", "size", "confidence", "junk", "face", "faceScore"}],
       "lookOrder": {"clean": [head index, ...], "all": [...]},
       "similar": [[head index, ...], ...], "similarScores": [[score, ...], ...]}
It is written to a temporary name, forced to disk and renamed, and is redone
when the scene list changes or the face check finishes after it was made.
"""

import json
import time
from pathlib import Path

import numpy as np

from . import cache, faces
from .heads import junk_reasons
from .pipeline import load_numbers, numbers_path

VERSION = 1
NEIGHBOURS = 80          # closest heads kept per head for "Find similar"
OPTIMAL_ORDER_MAX = 4000  # above this many heads the look order skips the neighbour arrangement (it grows fast)


def gallery_path(engine, source):
    store = engine.store(source)
    key = cache.settings_key(engine.numbers_key, faces.settings(), {"gallery": VERSION, "neighbours": NEIGHBOURS})
    return Path(store.base) / f"gallery-{key}.json"


def clips_digest(clip_keys):
    return cache.short_stable_id([*clip_keys, "charsearch-gallery"])


def read_saved(path, clip_keys, faces_done):
    """The saved gallery, or None when it is missing, damaged or out of date."""
    saved = cache.read_json(path)
    if (isinstance(saved, dict) and saved.get("version") == VERSION and saved.get("clips") == clips_digest(clip_keys)
            and saved.get("facesDone") == bool(faces_done) and isinstance(saved.get("heads"), list)):
        return saved
    return None


def collect(engine, source, windows):
    """(features (N, D) float32, heads, stills) for every head of the episode, in scene order."""
    from .matchers.ccip import CcipMatcher

    store = engine.store(source)
    folder = engine.numbers_dir(source.fingerprint)
    checked = faces.EpisodeFaces(faces.faces_dir(store.base, engine.sample_key), [spec.key for spec in source.clips])
    feats, heads, stills, still_numbers = [], [], [], {}
    for spec in source.clips:
        engine.check()
        window = windows[spec.clip_id]
        numbers = load_numbers(numbers_path(folder, spec.key))
        frames_record = store.frames_record(spec.key)
        cutouts_record = store.cutouts_record(spec.key)
        if numbers is None or frames_record is None or not cutouts_record:
            continue
        features, rows = CcipMatcher.cutout_rows(numbers)
        frames = {item["index"]: item for item in frames_record.get("frames", []) if item.get("file")}
        boxes = {item["index"]: item.get("cutouts") or [] for item in cutouts_record.get("frames", [])}
        scene_heads, scene_feats = [], []
        for number, row in enumerate(rows):
            frame_index, cutout_index = int(row[0]), int(row[1])
            frame = frames.get(frame_index)
            cutouts = boxes.get(frame_index) or []
            if frame is None or cutout_index >= len(cutouts):
                continue
            cutout = cutouts[cutout_index]
            path = str(store.frames_dir / frame["file"])
            if path not in still_numbers:
                still_numbers[path] = len(stills)
                stills.append(path)
            width, height = frame.get("width"), frame.get("height")
            confidence = cutout.get("score")
            confidence = None if confidence is None else round(float(confidence), 4)
            box = [int(v) for v in cutout["box"]] if cutout.get("box") else None
            scene_heads.append({
                "scene": int(window["index"]), "clipId": spec.clip_id, "frame": frame_index, "cutout": cutout_index,
                "still": still_numbers[path], "time": round(float(frame.get("time") or 0.0), 3),
                "box": box,
                "cropBox": [int(v) for v in cutout["cropBox"]] if cutout.get("cropBox") else box,
                "size": [width, height] if width and height else None,
                "confidence": confidence,
                "junk": junk_reasons(box, width, height, confidence),
            })
            scene_feats.append(np.asarray(features[number], dtype=np.float32))
        heads.extend(checked.apply(spec.key, scene_heads))
        feats.extend(scene_feats)
    dims = feats[0].shape[0] if feats else 768
    matrix = np.stack(feats).astype(np.float32) if feats else np.zeros((0, dims), dtype=np.float32)
    return matrix, heads, stills, checked.done


def load_native_parts():
    """Load scipy's compiled maths now. The job program calls this BEFORE it
    starts reading stdin for "cancel": on Windows, loading scipy's linear
    algebra library while another thread sits in a read on a pipe that stays
    open (the desktop shell never writes to it) froze the job for good, and
    not even a forced exit ended it (Trix S01E01 spun for 20 minutes,
    build log 2026-11-15)."""
    from scipy.cluster import hierarchy  # noqa: F401
    from scipy.spatial import distance  # noqa: F401


def is_clean(head):
    """Shown by default: not junk, and a face is visible (or not checked yet)."""
    return not head.get("junk") and head.get("face") is not False


def look_order(differences):
    """Head indices with similar-looking heads next to each other."""
    count = len(differences)
    if count < 3:
        return list(range(count))
    from scipy.cluster.hierarchy import leaves_list, linkage, optimal_leaf_ordering
    from scipy.spatial.distance import squareform

    condensed = squareform(differences, checks=False)
    tree = linkage(condensed, method="average")
    if count <= OPTIMAL_ORDER_MAX:
        tree = optimal_leaf_ordering(tree, condensed)
    return [int(i) for i in leaves_list(tree)]


def build(engine, source, windows, check=lambda: None):
    """The gallery payload (see the module notes)."""
    from .matchers.ccip import DEFAULT_VARIANT, VARIANTS, differences as ccip_differences

    cutoff = float(VARIANTS[DEFAULT_VARIANT]["cutoff"])
    features, heads, stills, faces_done = collect(engine, source, windows)
    check()
    diff = ccip_differences(features, features).astype(np.float64)
    diff = (diff + diff.T) / 2.0
    np.fill_diagonal(diff, 0.0)
    clean = [i for i, head in enumerate(heads) if is_clean(head)]
    order_all = look_order(diff)
    check()
    order_clean = [clean[i] for i in look_order(diff[np.ix_(clean, clean)])] if clean else []
    check()
    similar, similar_scores = [], []
    keep = min(NEIGHBOURS, max(0, len(heads) - 1))
    for i in range(len(heads)):
        row = diff[i].copy()
        row[i] = np.inf
        if keep <= 0:
            similar.append([])
            similar_scores.append([])
            continue
        nearest = np.argpartition(row, keep - 1)[:keep]
        nearest = nearest[np.argsort(row[nearest], kind="stable")]
        similar.append([int(j) for j in nearest])
        similar_scores.append([round(float(np.clip(1.0 - row[j] / (2.0 * cutoff), 0.0, 1.0)), 3) for j in nearest])
    return {
        "version": VERSION, "clips": clips_digest([spec.key for spec in source.clips]), "facesDone": bool(faces_done),
        "stills": stills, "heads": heads, "lookOrder": {"clean": order_clean, "all": order_all},
        "similar": similar, "similarScores": similar_scores, "madeAt": time.time(),
    }


def save(path, payload):
    cache.atomic_write_bytes(path, json.dumps(payload, separators=(",", ":")).encode("utf-8"), durable=True)
