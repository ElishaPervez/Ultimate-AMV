"""TEST STAND-IN for the web-API shape. Not a real matcher; no network.

It behaves like a rate-limited web matcher so the pipeline's web path is
exercised and the Decisions API builder has a template:
- keeps_numbers is False: nothing is saved per clip except the final score;
- score_batch_size clips are "sent" per pretend request, each request goes
  through ctx.rate_limiter(...).acquire(tokens) and is counted in ctx.usage;
- it judges WHOLE FRAMES (a web model may prefer them to cutouts);
- its "answer" is the colour-histogram similarity of the frames.
Settings: {"failEvery": N} makes every Nth pretend request raise, to test
per-batch errors.
"""

import numpy as np

from .base import ClipScore, Matcher
from .colour_standin import colour_histogram

TOKENS_PER_IMAGE = 258  # a made-up figure, only so token counting is exercised


class WebStandInMatcher(Matcher):
    label = "Web-shaped stand-in (TEST ONLY, no network, not a real matcher)"
    stand_in = True
    uses_network = True
    keeps_numbers = False
    score_batch_size = 4
    default_threshold = 0.6

    def __init__(self, settings, ctx):
        super().__init__(settings, ctx)
        self._requests = 0

    def prepare_reference(self, references):
        hists = [colour_histogram(frame.image()) for ref in references for frame in ref.frames]
        if not hists:
            raise ValueError("The reference has no readable frames.")
        return {"hists": np.stack(hists), "images": len(hists)}

    def score(self, reference, clips):
        images = reference["images"] + sum(len(clip.frames) for clip in clips)
        tokens = images * TOKENS_PER_IMAGE
        limiter = self.ctx.rate_limiter(self.name, requests_per_minute=200, tokens_per_minute=50_000,
                                        requests_per_day=10_000)
        limiter.acquire(tokens)
        self._requests += 1
        self.ctx.usage.add(requests=1, tokens=tokens, images=images)
        fail_every = int(self.settings.get("failEvery") or 0)
        if fail_every and self._requests % fail_every == 0:
            raise RuntimeError("pretend web request failed")
        results = []
        for clip in clips:
            best, best_frame = -1.0, None
            for frame in clip.frames:
                hist = colour_histogram(frame.image())
                value = float(np.minimum(hist[None, :], reference["hists"]).sum(axis=1).max())
                if value > best:
                    best, best_frame = value, frame.index
            results.append(ClipScore(max(0.0, best), frame=best_frame, cutout=None, detail={"judged": "whole frames"}))
        return results


MATCHER_CLASS = WebStandInMatcher
