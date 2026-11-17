"""The matcher plug-in point.

A matcher decides how alike a clip is to the reference character. The
pipeline does everything else: it samples frames, cuts out each character,
saves results per clip, streams one result line per clip, and applies no
strictness (whoever reads the saved scores does that, so changing it needs
no re-scan).

How to add a matcher (no pipeline edits):
1. Create amv_charsearch/matchers/<module>.py. The matcher's name is the
   module name with "_" turned into "-" (ccip.py -> "ccip",
   gemini_decision.py -> "gemini-decision").
2. In it, define a subclass of Matcher and set MATCHER_CLASS = <the class>.
   Keep heavy imports (onnxruntime, requests) inside methods, so listing
   matchers stays cheap.

Two shapes fit:
- Local model ("keeps numbers"): set keeps_numbers = True and implement
  describe() to turn one clip's cutouts (or frames) into arrays once. The
  pipeline saves them per clip (.npz, no pickle) and hands them back in
  clip.numbers on every later search, so score() only compares arrays and
  the model never runs on a clip twice. describe_many() may be overridden
  to batch several clips through the model at once.
- Web API: keeps_numbers = False. Set score_batch_size to how many clips one
  request may judge; score() then gets up to that many clips at once and
  picks what to send (whole frames via frame.image(), cutouts via
  cutout.image()). Wrap every request in ctx.rate_limiter(...).acquire()
  and report what it cost with ctx.usage.add(...). Scores are saved per
  reference, so the same search never pays twice.

Every clip ends with one ClipScore: a score in [0, 1] (higher = more likely
the same character) plus which frame and cutout explain it, or an error.
"""

import json
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


class DailyLimitReached(RuntimeError):
    """Raised by RateLimiter.acquire when the per-day request budget is used up.
    The pipeline turns it into an error line for every clip not yet scored and
    then finishes normally."""


class SearchCancelled(RuntimeError):
    """Raised inside a matcher (for example while waiting on the rate limiter)
    when the user cancelled the search."""


@dataclass
class FrameView:
    index: int          # position in the clip's sample list (0, 1, 2)
    time: float         # seconds in the episode (or file)
    width: int
    height: int
    load: Callable[[], Any] = field(repr=False, default=None)  # returns a PIL RGB image
    path: Optional[str] = None  # the saved JPEG (same pixels as image())

    def image(self):
        return self.load()


@dataclass
class CutoutView:
    frame_index: int    # which FrameView it was cut from
    index: int          # cutout number within that frame
    label: str          # detector label
    score: float        # detector confidence
    box: List[int]      # [x0, y0, x1, y1] detector box in frame pixels
    crop_box: List[int]  # the padded box actually cropped
    load: Callable[[], Any] = field(repr=False, default=None)

    def image(self):
        return self.load()


@dataclass
class ClipNumbers:
    """What a keeps-numbers matcher saves per clip (an .npz on disk).

    arrays: name -> numpy array (plain numbers only; saved without pickle).
    meta: small JSON-able dict, for example which cutout each row came from.
    """

    arrays: Dict[str, Any]
    meta: Dict[str, Any] = field(default_factory=dict)


@dataclass
class ClipView:
    key: str            # cache key of the clip (time range based)
    clip_id: str        # the id the caller sent (UI clip id), echoed back
    start: float
    end: float
    frames: List[FrameView]
    cutouts: List[CutoutView]
    numbers: Optional[ClipNumbers] = None
    source: str = "clip"  # "clip" or "image" (a reference picture)
    unavailable: List[Dict[str, Any]] = field(default_factory=list)  # frames that could not be read, with reasons


@dataclass
class ClipScore:
    score: Optional[float]          # 0..1, higher = more likely the same character; None only with error
    frame: Optional[int] = None     # FrameView.index that decided it
    cutout: Optional[int] = None    # CutoutView.index within that frame, or None for a whole frame
    detail: Dict[str, Any] = field(default_factory=dict)  # JSON-able, matcher specific
    error: Optional[str] = None     # set when this clip could not be judged


class UsageCounter:
    """Requests, tokens and images a web matcher used during one run.
    Reported in the job's progress and done lines and in scoring results."""

    def __init__(self):
        self._lock = threading.Lock()
        self.requests = 0
        self.tokens = 0
        self.images = 0

    def add(self, requests=0, tokens=0, images=0):
        with self._lock:
            self.requests += int(requests)
            self.tokens += int(tokens)
            self.images += int(images)

    def snapshot(self):
        with self._lock:
            return {"requests": self.requests, "tokens": self.tokens, "images": self.images}


class RateLimiter:
    """Blocks until a request fits the per-minute request and token limits and
    the per-day request limit. The day count is kept in a small JSON file so
    it survives restarts (local calendar day). acquire() raises
    DailyLimitReached when the day's budget is spent and SearchCancelled when
    the search is cancelled while waiting."""

    def __init__(self, requests_per_minute=None, tokens_per_minute=None, requests_per_day=None,
                 state_file=None, cancelled=lambda: False, clock=time.monotonic, sleep=time.sleep, today=date.today):
        self.rpm, self.tpm, self.rpd = requests_per_minute, tokens_per_minute, requests_per_day
        self.state_file = Path(state_file) if state_file else None
        self.cancelled, self.clock, self.sleep, self.today = cancelled, clock, sleep, today
        self._requests, self._tokens = deque(), deque()
        self._lock = threading.Lock()

    def _day_count(self):
        if not self.state_file or not self.state_file.is_file():
            return 0
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return 0
        return int(data.get(self.today().isoformat(), 0))

    def _save_day_count(self, count):
        if not self.state_file:
            return
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps({self.today().isoformat(): count}), encoding="utf-8")

    def acquire(self, tokens=0):
        with self._lock:
            day = self._day_count()
            if self.rpd is not None and day >= self.rpd:
                raise DailyLimitReached(f"Daily limit of {self.rpd} requests reached; try again tomorrow.")
            while True:
                if self.cancelled():
                    raise SearchCancelled("Search cancelled.")
                now = self.clock()
                while self._requests and now - self._requests[0] >= 60:
                    self._requests.popleft()
                while self._tokens and now - self._tokens[0][0] >= 60:
                    self._tokens.popleft()
                used_tokens = sum(count for _, count in self._tokens)
                fits_requests = self.rpm is None or len(self._requests) < self.rpm
                fits_tokens = self.tpm is None or not self._tokens or used_tokens + tokens <= self.tpm
                if fits_requests and fits_tokens:
                    break
                waits = []
                if not fits_requests:
                    waits.append(60 - (now - self._requests[0]))
                if not fits_tokens:
                    waits.append(60 - (now - self._tokens[0][0]))
                self.sleep(max(0.05, min(0.5, min(waits))))
            now = self.clock()
            self._requests.append(now)
            if tokens:
                self._tokens.append((now, int(tokens)))
            self._save_day_count(day + 1)


class MatcherContext:
    """What the pipeline hands every matcher.

    device: "cpu" or "gpu" (what the user picked; "auto" is resolved to "gpu"
    and the matcher falls back itself). models_dir: where to keep model files
    (the app's tools\\models folder). usage: a UsageCounter. cancelled():
    True once the user cancelled. log(msg): a line in the job output.
    rate_limiter(...): one shared RateLimiter per matcher name.
    """

    def __init__(self, device="gpu", models_dir=None, state_dir=None, cancelled=lambda: False, log=lambda message: None):
        self.device = device
        self.models_dir = Path(models_dir) if models_dir else None
        self.state_dir = Path(state_dir) if state_dir else None
        self.cancelled = cancelled
        self.log = log
        self.usage = UsageCounter()
        self._limiters = {}

    def rate_limiter(self, name, requests_per_minute=None, tokens_per_minute=None, requests_per_day=None):
        if name not in self._limiters:
            state_file = self.state_dir / "character_search_usage" / f"{name}.json" if self.state_dir else None
            self._limiters[name] = RateLimiter(requests_per_minute, tokens_per_minute, requests_per_day,
                                               state_file=state_file, cancelled=self.cancelled)
        return self._limiters[name]


class Matcher:
    name = ""                 # filled from the module name by the registry
    label = ""                # shown to the user
    version = "1"             # bump to drop this matcher's saved numbers and scores
    stand_in = False          # True only for test stand-ins
    keeps_numbers = False     # True: describe() once per clip, saved; score() compares numbers
    describe_batch_size = 1   # clips per describe_many() call
    score_batch_size = 1      # clips per score() call (one web request can judge several)
    default_threshold = 0.5   # suggested starting strictness for the UI and reports
    uses_network = False      # True for web matchers (scoring reports requests and tokens)

    def __init__(self, settings, ctx):
        self.settings = dict(settings or {})
        self.ctx = ctx

    def cache_settings(self):
        """Settings that change numbers or scores. Hashed into cache folder
        names, so changing one starts a fresh cache instead of mixing."""
        return self.settings

    def model_specs(self):
        """Model files this matcher downloads on first use (detector.DetectorSpec
        each). The job fetches them up front so the first run can show a
        download percentage. Web matchers have none."""
        return []

    def describe(self, clip):
        """keeps_numbers matchers: return ClipNumbers for one clip. A clip whose
        detector found no character never reaches score() (it scores 0)."""
        raise NotImplementedError

    def describe_many(self, clips):
        """keeps_numbers matchers: ClipNumbers for each clip, same order.
        Override to run several clips through the model in one batch."""
        return [self.describe(clip) for clip in clips]

    def prepare_reference(self, references):
        """references: list of ClipView (1 to 3; a reference picture is a
        ClipView with one frame and source "image"). keeps_numbers matchers
        find their numbers in reference.numbers. Return any object score()
        needs. Raise ValueError with a readable message if unusable."""
        raise NotImplementedError

    def prepare_cast(self, groups):
        """Several characters in one search (one list of reference ClipViews
        per character). Matchers that support it return a reference whose
        score() puts a "characters" list (one {"score"} per character, same
        order) in each ClipScore's detail."""
        raise ValueError(f"The {self.name or 'selected'} matcher cannot search for several characters at once.")

    def score(self, reference, clips):
        """Return one ClipScore per clip, in the same order. Raising fails
        only this batch (each clip gets an error line); DailyLimitReached
        stops all further scoring."""
        raise NotImplementedError

    def close(self):
        pass
