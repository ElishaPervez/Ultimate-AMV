"""TEST STAND-IN matcher: colour histograms. Not a real matcher.

It exists only so the whole pipeline (including the save-numbers-once,
compare-later path) runs end to end before CCIP or the Decisions API
matcher land. Its scores mean "similar colours", nothing more.

Shape: keeps numbers. describe() turns every cutout into a colour histogram
once (saved per clip). A clip with no cutouts never reaches score() (the
pipeline scores it 0); describe() still falls back to whole frames for
callers that describe such a clip directly. score() only compares saved
histograms.
"""

import numpy as np

from .base import ClipNumbers, ClipScore, Matcher

_BINS = (8, 4, 4)  # hue, saturation, value
_SIZE = int(np.prod(_BINS))


def colour_histogram(image):
    small = image.copy()
    small.thumbnail((96, 96))  # measured: full-size crops made describe take 44 s per episode
    hsv = np.asarray(small.convert("HSV"), dtype=np.uint8).reshape(-1, 3).astype(np.int64)
    index = (hsv[:, 0] * _BINS[0] // 256) * (_BINS[1] * _BINS[2]) + (hsv[:, 1] * _BINS[1] // 256) * _BINS[2] \
        + hsv[:, 2] * _BINS[2] // 256
    hist = np.bincount(index, minlength=_SIZE).astype(np.float32)
    total = float(hist.sum())
    return hist / total if total > 0 else hist


def intersection(a, b):
    return float(np.minimum(a, b).sum())


class ColourStandInMatcher(Matcher):
    label = "Colour stand-in (TEST ONLY, not a real matcher)"
    version = "3"
    stand_in = True
    keeps_numbers = True
    describe_batch_size = 4
    default_threshold = 0.6

    def describe(self, clip):
        rows, refs = [], []
        for cutout in clip.cutouts:
            rows.append(colour_histogram(cutout.image()))
            refs.append([cutout.frame_index, cutout.index])
        if not rows:
            for frame in clip.frames:
                rows.append(colour_histogram(frame.image()))
                refs.append([frame.index, None])
        hists = np.stack(rows).astype(np.float32) if rows else np.zeros((0, _SIZE), dtype=np.float32)
        return ClipNumbers(arrays={"hists": hists}, meta={"rows": refs})

    def prepare_reference(self, references):
        rows = [ref.numbers.arrays["hists"] for ref in references if ref.numbers is not None]
        rows = [row for row in rows if len(row)]
        if not rows:
            raise ValueError("The reference clip(s) gave nothing to compare (no readable frames).")
        return np.concatenate(rows)

    def score(self, reference, clips):
        results = []
        for clip in clips:
            hists = clip.numbers.arrays["hists"] if clip.numbers is not None else np.zeros((0, _SIZE))
            if not len(hists):
                results.append(ClipScore(0.0, detail={"reason": "no readable frames"}))
                continue
            values = np.minimum(hists[:, None, :], reference[None, :, :]).sum(axis=2).max(axis=1)
            best_row = int(values.argmax())
            frame, cutout = clip.numbers.meta["rows"][best_row]
            results.append(ClipScore(float(values[best_row]), frame=frame, cutout=cutout,
                                     detail={"compared": int(len(hists))}))
        return results


MATCHER_CLASS = ColourStandInMatcher
