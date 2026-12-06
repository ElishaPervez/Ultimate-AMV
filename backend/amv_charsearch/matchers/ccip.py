"""CCIP character matcher (DeepGHS, run locally on plain onnxruntime).

CCIP has two parts:
- a feature model (model_feat.onnx, about 150 MB for the default variant)
  that turns one character picture into 768 numbers;
- a compare step (model_metrics.onnx, 1.6 KB) that turns two such lists into
  a difference from 0 (same) to 1. Lower means more alike.

Both are reproduced here without imgutils (it installs onnxruntime by itself
on first use). Preprocessing follows imgutils/metrics/ccip.py
(_preprocess_image, _normalize; MIT, DeepGHS): RGB, resize straight to
384 x 384 with bilinear resampling, CHW / 255, then per-channel CLIP
mean/std. The compare step was read from the default variant's
model_metrics.onnx graph on 2026-11-13: it L2-normalises both lists, takes
the cosine c, and returns clip((29.186422 - 29.186419 * c) / 58.372845, 0, 1),
which is (1 - c) / 2 to seven digits. It is done in numpy here, so comparing
saved numbers runs no model at all.

Rules (all documented in docs/character-search/ccip-handoff.md):
- Numbers: every cutout of every sampled frame is run through the feature
  model once and saved per clip. A clip with no cutouts saves no numbers:
  whole frames are never compared (on a full episode they matched almost any
  reference), and the pipeline scores such a clip 0 without asking the
  matcher. Rows marked with cutout None (whole frames saved by older
  versions) are ignored when comparing.
- Reference: per reference frame, only the LARGEST cutout (by box area) is
  kept, since the reference clip is supposed to show one character clearly
  and the largest box is that character in almost every shot. Setting
  "reference": "all" keeps every cutout instead. A reference frame with no
  cutout is skipped; a reference with no cutout at all is refused with
  "no character found" instead of being compared as a whole picture.
- Combining (setting "combine"): "best" (default) = the lowest difference
  between any cutout in the clip and any reference row. "frame-mean" = for
  each sampled frame its best difference, then the mean over frames.
- Several characters (prepare_cast / score_cast): each cutout is given to
  the one character it is closest to, and each character scores its best
  assigned cutout ("best" rule only).
- Score: score = clip(1 - difference / (2 * cutoff), 0, 1). Monotonic; the
  variant's published cutoff lands on exactly 0.5 (the default strictness),
  difference 0 is 1.0, twice the cutoff or more is 0.0. The raw difference
  and the cutoff are kept in the clip detail so results can be
  re-thresholded without re-running.
"""

import time

import numpy as np

from ..heads import head_entries
from .base import ClipNumbers, ClipScore, Matcher

FEATURE_SIZE = 768
INPUT_SIZE = 384
MEAN = np.asarray((0.48145466, 0.4578275, 0.40821073), dtype=np.float32)
STD = np.asarray((0.26862954, 0.26130258, 0.27577711), dtype=np.float32)
FEATURE_BATCH = 8  # cutouts per feature-model call on the CPU
# On the GPU, measured 2026-11-14 on an RTX 5060 Ti (CUDA 13 runtime folder):
# 2 to 4 pictures per call is fastest (about 100 per second); bigger
# batches get slower and 64 overflows 8 GB of video memory. Re-measured
# 2026-11-18 (CUDA 12 build): 12.7 ms per picture at both 2 and 4, and 2
# needs about 270 MB less graphics memory.
GPU_FEATURE_BATCH = 2
PREP_WORKERS = 4  # threads that resize and normalise pictures while the model runs

# Files and published cutoffs from huggingface.co/deepghs/ccip_onnx
# (<variant>/metrics.json "threshold"; sizes and SHA-256 from the repo's
# file listing). Weights are tagged "openrail" with no licence text: fine for
# testing, NOT cleared for shipping.
VARIANTS = {
    "ccip-caformer-24-randaug-pruned": {
        "cutoff": 0.17847511429108218,
        "feat": (150248245, "4ea118d16496274f4f6e08d3afc768cc592389e8f7f32f8732ce2215c228ac5f"),
        "metrics": (1649, "7e4646fdfbe369ad485b227ec47ac4092c98b8deef3af44e19fdbd8ba7bc25c1"),
    },
    # Not downloaded or run yet (384 MB). Its compare model is a different
    # file (1,618 bytes): check that differences() still matches it before
    # trusting results (tmp/verify_ccip.py in the CCIP checkout did that for the default).
    "ccip-caformer_b36-24": {
        "cutoff": 0.21323118981474148,
        "feat": (383591416, "c1e7333a55c2ad9e03cd340c635e96c9c1d86f0836fa7eae65720e7c9c94ee51"),
        "metrics": (1618, "816f291e385e854896276ff283dc83eac4966e5f51ab10260fee50de3ca9b8e3"),
    },
}
DEFAULT_VARIANT = "ccip-caformer-24-randaug-pruned"
COMBINE_RULES = ("best", "frame-mean")
REFERENCE_RULES = ("largest", "all")


def model_spec(variant, part):
    """A detector.DetectorSpec for one CCIP file, so detector.ensure_model
    downloads it once (to a .part file, renamed only when complete)."""
    from ..detector import DetectorSpec

    size, sha = VARIANTS[variant][part]
    if sha is None:
        raise ValueError(f"CCIP variant '{variant}' has no recorded checksum yet; add it to VARIANTS before use.")
    file_name = "model_feat.onnx" if part == "feat" else "model_metrics.onnx"
    return DetectorSpec(
        key=f"ccip-{part}", label=f"CCIP {variant} {part}",
        url=f"https://huggingface.co/deepghs/ccip_onnx/resolve/main/{variant}/{file_name}",
        size=size, sha256=sha, relative_path=f"models/deepghs/{variant}/{file_name}",
        confidence=0.0, iou=0.0,
    )


def preprocess(image, size=INPUT_SIZE):
    """PIL image -> (3, size, size) float32, as imgutils' _preprocess_image."""
    from PIL import Image

    resized = image.convert("RGB").resize((size, size), resample=Image.BILINEAR)
    data = np.asarray(resized, dtype=np.float32).transpose(2, 0, 1) / 255.0
    return ((data - MEAN[:, None, None]) / STD[:, None, None]).astype(np.float32)


def differences(a, b):
    """CCIP compare step: (N, 768) x (M, 768) -> (N, M) differences in [0, 1]."""
    a = np.asarray(a, dtype=np.float32)
    b = np.asarray(b, dtype=np.float32)
    if not len(a) or not len(b):
        return np.zeros((len(a), len(b)), dtype=np.float32)
    a = a / np.maximum(np.linalg.norm(a, axis=1, keepdims=True), 1e-12)
    b = b / np.maximum(np.linalg.norm(b, axis=1, keepdims=True), 1e-12)
    return np.clip((1.0 - a @ b.T) / 2.0, 0.0, 1.0)


def difference_to_score(difference, cutoff):
    """Monotonic: 0 -> 1.0, cutoff -> 0.5, 2 * cutoff or more -> 0.0."""
    return float(np.clip(1.0 - float(difference) / (2.0 * cutoff), 0.0, 1.0))


def score_to_difference(score, cutoff):
    """Inverse of difference_to_score inside (0, 1): the difference a strictness stands for."""
    return (1.0 - float(score)) * 2.0 * cutoff


def _area(box):
    return max(0, box[2] - box[0]) * max(0, box[3] - box[1])


class CcipMatcher(Matcher):
    label = "CCIP (DeepGHS anime character model, local)"
    version = "1"
    stand_in = False
    keeps_numbers = True
    describe_batch_size = 4
    score_batch_size = 1  # scoring is a tiny numpy step; 1 lets each clip's line out the moment it is ready
    default_threshold = 0.5  # = the variant's published cutoff, see difference_to_score
    uses_network = False

    def __init__(self, settings, ctx):
        super().__init__(settings, ctx)
        self.variant = str(self.settings.get("variant") or DEFAULT_VARIANT)
        if self.variant not in VARIANTS:
            raise ValueError(f"Unknown CCIP variant '{self.variant}'. Known: {', '.join(VARIANTS)}.")
        self.combine = str(self.settings.get("combine") or "best")
        if self.combine not in COMBINE_RULES:
            raise ValueError(f"CCIP combine must be one of {', '.join(COMBINE_RULES)}.")
        self.reference_rule = str(self.settings.get("reference") or "largest")
        if self.reference_rule not in REFERENCE_RULES:
            raise ValueError(f"CCIP reference must be one of {', '.join(REFERENCE_RULES)}.")
        self.cutoff = float(VARIANTS[self.variant]["cutoff"])
        self._session = None
        self._model_file = None
        self._pool = None
        self.providers = []
        self.device = None  # "gpu" or "cpu": what the feature model really runs on, once loaded
        self.feature_batch = FEATURE_BATCH
        self.feature_images = 0
        self.feature_seconds = 0.0

    def cache_settings(self):
        return {"variant": self.variant, "combine": self.combine, "reference": self.reference_rule}

    def model_specs(self):
        return [model_spec(self.variant, "feat")]

    # -- feature step ------------------------------------------------------

    def _open(self):
        if self._session is not None:
            return self._session
        from .. import detector as detector_mod

        from .. import gpu_runtime

        root = self.ctx.models_dir.parent if self.ctx.models_dir else None
        path = detector_mod.ensure_model(model_spec(self.variant, "feat"), root=root)
        self._model_file = path
        use_gpu = self.ctx.device != "cpu"
        self._session = gpu_runtime.create_session(path, use_gpu, log=self.ctx.log,
                                                   cap_mb=gpu_runtime.SESSION_CAP_MB["ccip"])
        self.providers = list(self._session.get_providers())
        self.device = gpu_runtime.session_device(self.providers)
        self.feature_batch = GPU_FEATURE_BATCH if self.device == "gpu" else FEATURE_BATCH
        self.ctx.log(f"CCIP {self.variant} loaded on {', '.join(self.providers)}.")
        if use_gpu and self.device != "gpu":
            self.ctx.log("GPU was requested but onnxruntime could not use CUDA here; CCIP runs on the CPU.")
        return self._session

    def _prep_pool(self):
        if self._pool is None:
            from concurrent.futures import ThreadPoolExecutor

            self._pool = ThreadPoolExecutor(max_workers=PREP_WORKERS, thread_name_prefix="ccip-prep")
        return self._pool

    def features(self, images):
        """PIL images -> (N, 768) float32 feature rows. Pictures are prepared
        on worker threads while the model runs on earlier batches."""
        if not images:
            return np.zeros((0, FEATURE_SIZE), dtype=np.float32)
        session = self._open()
        started = time.perf_counter()
        prepared = [self._prep_pool().submit(preprocess, image) for image in images]
        rows = []
        size = max(1, int(self.feature_batch))
        try:
            for offset in range(0, len(images), size):
                batch = np.stack([future.result() for future in prepared[offset:offset + size]])
                rows.append(np.asarray(self._run(batch), dtype=np.float32))
        finally:
            for future in prepared:
                future.cancel()
        self.feature_seconds += time.perf_counter() - started
        before = self.feature_images
        self.feature_images += len(images)
        if self.feature_images // 100 > before // 100:  # a speed line every 100 pictures, never after "done"
            self.ctx.log(self.speed_summary())
        return np.concatenate(rows)

    def _run(self, batch):
        """One feature-model call. A graphics card call that fails (out of
        graphics memory on a small card, a driver fault) never stops the job:
        CCIP moves to the processor for the rest of this run and redoes that
        call there."""
        from .. import gpu_runtime

        try:
            (output,) = gpu_runtime.run(self._session, ["output"], {"input": batch})
            return output
        except Exception as error:  # noqa: BLE001 - see the docstring
            if self.device != "gpu":
                raise
            self.ctx.log(f"The graphics card failed on CCIP ({type(error).__name__}: {str(error)[:300]}); "
                         "it continues on the processor.")
            self._session = gpu_runtime.create_session(self._model_file, False, log=self.ctx.log)
            self.providers = list(self._session.get_providers())
            self.device = gpu_runtime.session_device(self.providers)
            self.feature_batch = FEATURE_BATCH
            return self._run(batch)

    def speed_summary(self):
        each = 1000.0 * self.feature_seconds / max(1, self.feature_images)
        return (f"CCIP feature step: {self.feature_images} pictures in {self.feature_seconds:.1f} s "
                f"({each:.0f} ms each) on {', '.join(self.providers) or 'cpu'}.")

    def describe_many(self, clips):
        images, owners, rows_meta = [], [], []
        for number, clip in enumerate(clips):
            rows = []
            if clip.cutouts:
                # Each still is decoded once and every cutout cropped from it
                # (same pixels as cutout.image(), which decodes per cutout).
                by_index = {frame.index: frame for frame in clip.frames}
                decoded = {}
                for cutout in clip.cutouts:
                    frame = by_index.get(cutout.frame_index)
                    if frame is None or cutout.crop_box is None:
                        images.append(cutout.image())
                    else:
                        if cutout.frame_index not in decoded:
                            decoded[cutout.frame_index] = frame.image()
                        images.append(decoded[cutout.frame_index].crop(tuple(cutout.crop_box)))
                    rows.append([cutout.frame_index, cutout.index, _area(cutout.box)])
            # No cutouts: no numbers. Whole frames are never compared.
            owners.extend([number] * len(rows))
            rows_meta.append(rows)
        feats = self.features(images)
        owners = np.asarray(owners, dtype=np.int64)
        results = []
        for number in range(len(clips)):
            mine = feats[owners == number] if len(owners) else np.zeros((0, FEATURE_SIZE), dtype=np.float32)
            results.append(ClipNumbers(arrays={"features": mine.astype(np.float32)},
                                       meta={"rows": rows_meta[number], "variant": self.variant}))
        return results

    def describe(self, clip):
        return self.describe_many([clip])[0]

    # -- reference and scoring ----------------------------------------------

    @staticmethod
    def cutout_rows(numbers):
        """(features, rows) of one clip's saved numbers, keeping only rows that
        came from a character cutout (whole-frame rows from older saves are
        dropped)."""
        if numbers is None or not len(numbers.arrays.get("features", ())):
            return np.zeros((0, FEATURE_SIZE), dtype=np.float32), []
        feats = numbers.arrays["features"]
        rows = numbers.meta.get("rows", [])
        keep = [number for number, row in enumerate(rows) if row[1] is not None]
        if len(keep) == len(rows):
            return feats, rows
        return feats[keep] if keep else np.zeros((0, FEATURE_SIZE), dtype=np.float32), [rows[n] for n in keep]

    def reference_rows(self, reference):
        """Pick the reference feature rows from one reference ClipView's numbers."""
        feats, rows = self.cutout_rows(reference.numbers)
        if not len(feats):
            return feats, []
        if self.reference_rule == "all":
            return feats, [list(row[:2]) for row in rows]
        best = {}
        for number, (frame, _cutout, area) in enumerate(rows):
            if frame not in best or area > rows[best[frame]][2]:
                best[frame] = number
        picked = sorted(best.values())
        return feats[picked], [list(rows[n][:2]) for n in picked]

    def prepare_reference(self, references):
        from ..pipeline import NoCharacterInReference

        parts, used = [], []
        for reference in references:
            feats, rows = self.reference_rows(reference)
            if not len(feats):
                # Never compared as a whole picture.
                raise NoCharacterInReference(reference.clip_id)
            parts.append(feats)
            used.extend([[reference.clip_id] + row for row in rows])
        if not parts:
            raise ValueError("The search needs at least one reference.")
        return {"features": np.concatenate(parts), "rows": used}

    def prepare_cast(self, groups):
        """Several characters in one search: groups is one list of reference
        ClipViews per character. Every reference row remembers its character
        (owners), so score() can give each found person to one character.
        An empty list is a character left out of the search (an Exclude card
        with no usable picture): it keeps its place in the card order, nobody
        is ever given to it and it scores 0 in every scene."""
        empty = {"features": np.zeros((0, FEATURE_SIZE), dtype=np.float32), "rows": []}
        prepared = [self.prepare_reference(views) if views else empty for views in groups]
        if len(prepared) < 2:
            raise ValueError("A search for several characters needs at least two of them.")
        if not any(views for views in groups):
            raise ValueError("The search needs at least one reference.")
        owners = np.concatenate([np.full(len(p["features"]), n, dtype=np.int64) for n, p in enumerate(prepared)])
        rows = [[n] + row for n, p in enumerate(prepared) for row in p["rows"]]
        return {"features": np.concatenate([p["features"] for p in prepared]), "rows": rows,
                "owners": owners, "count": len(prepared)}

    def score_cast(self, reference, clips):
        """Per-person assignment. In every still, each found person (cutout)
        goes to the ONE character whose reference rows it is closest to, so a
        face never counts for two characters, and a face that is plainly
        Kaguya is never counted as a look-alike other character. A
        character's score in the scene is its best assigned person's score
        (0.0 if nobody was assigned to it); the page then applies the
        strictness to each character. Assignment does not depend on the
        strictness: the closest character stays the closest at any cutoff."""
        ref, owners, count = reference["features"], reference["owners"], reference["count"]
        results = []
        for clip in clips:
            feats, rows = self.cutout_rows(clip.numbers)
            if not len(feats):
                results.append(ClipScore(0.0, detail={"reason": "no character found", "cutoff": self.cutoff,
                                                      "characters": [{"score": 0.0} for _ in range(count)]}))
                continue
            diffs = differences(feats, ref)  # (people, reference rows)
            # A character with no reference rows (left out) is never the closest.
            per_character = np.stack([diffs[:, owners == n].min(axis=1) if (owners == n).any()
                                      else np.full(len(feats), np.inf, dtype=np.float32) for n in range(count)], axis=1)
            closest = per_character.argmin(axis=1)
            characters = []
            for n in range(count):
                mine = np.flatnonzero(closest == n)
                if not len(mine):
                    characters.append({"score": 0.0})
                    continue
                row = int(mine[per_character[mine, n].argmin()])
                difference = float(per_character[row, n])
                characters.append({"score": round(difference_to_score(difference, self.cutoff), 6),
                                   "difference": round(difference, 5),
                                   "frame": rows[row][0], "cutout": rows[row][1]})
            best_row = int(per_character.min(axis=1).argmin())
            difference = float(per_character[best_row].min())
            own = per_character[np.arange(len(rows)), closest]
            people = head_entries(clip, rows, closest.tolist(),
                                  [difference_to_score(float(d), self.cutoff) for d in own])
            results.append(ClipScore(
                difference_to_score(difference, self.cutoff), frame=rows[best_row][0], cutout=rows[best_row][1],
                detail={"difference": round(difference, 5), "cutoff": self.cutoff, "variant": self.variant,
                        "combine": "assign", "compared": int(len(feats)), "referenceRows": int(len(ref)),
                        "characters": characters, "heads": people},
            ))
        return results

    def score(self, reference, clips):
        if "owners" in reference:
            return self.score_cast(reference, clips)
        ref = reference["features"]
        results = []
        for clip in clips:
            feats, rows = self.cutout_rows(clip.numbers)
            if not len(feats):
                results.append(ClipScore(0.0, detail={"reason": "no character found", "cutoff": self.cutoff}))
                continue
            diffs = differences(feats, ref)          # (rows, reference rows)
            per_row = diffs.min(axis=1)
            best_row = int(per_row.argmin())
            frame, cutout = rows[best_row][0], rows[best_row][1]
            if self.combine == "frame-mean":
                per_frame = {}
                for number, row in enumerate(rows):
                    per_frame[row[0]] = min(per_frame.get(row[0], 1.0), float(per_row[number]))
                difference = float(np.mean(list(per_frame.values())))
            else:
                difference = float(per_row[best_row])
            results.append(ClipScore(
                difference_to_score(difference, self.cutoff), frame=frame, cutout=cutout,
                detail={"difference": round(difference, 5), "bestDifference": round(float(per_row[best_row]), 5),
                        "cutoff": self.cutoff, "variant": self.variant, "combine": self.combine,
                        "compared": int(len(feats)), "referenceRows": int(len(ref)),
                        "wholeFrame": cutout is None,
                        "heads": head_entries(clip, rows, None,
                                              [difference_to_score(float(d), self.cutoff) for d in per_row])},
            ))
        return results

    def close(self):
        # No log line here: the search job closes the matcher after its "done"
        # line, and nothing may follow "done".
        self._session = None
        if self._pool is not None:
            self._pool.shutdown(wait=False, cancel_futures=True)
            self._pool = None


MATCHER_CLASS = CcipMatcher
