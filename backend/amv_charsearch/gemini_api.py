"""Google's Decisions API (model gemini-decision-2) over plain HTTPS.

Only the standard library is used (urllib), so nothing new is installed into
the bundled Python. One request sends a shared input (reference pictures, a
video piece, some rules) and up to 1,000 yes/no ("noul") questions; every
answer comes back as a probability from 0 to 1 in answers.<id>.noul.

The key is read from ULTIMATE_AMV_GEMINI_KEY, which the desktop shell sets
from Windows Credential Manager for this one process. It is only ever put in
the request header and is scrubbed from every message this module makes.

Pacing: the free tier allows 50,000 input tokens per minute (2026-12-17). A
shared window file keeps the tokens sent in the last 61 s across jobs, so a
search started right after another one still stays under the limit. When
Google refuses anyway (HTTP 429 per-minute limit) the request waits and goes
again by itself; a daily quota stops the search.
"""

import base64
import io
import json
import os
import threading
import time
from pathlib import Path

URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
MODEL = "gemini-decision-2"
KEY_ENV = "ULTIMATE_AMV_GEMINI_KEY"

# Tokens per rolling window. Free: 48,000 of Google's 50,000 per minute, as in
# the experiment that was never refused. Paid limits depend on the account's
# tier (only shown in AI Studio), so "paid" only lifts our own pacing and lets
# Google's 429 answers set the pace.
TOKEN_BUDGET = {"free": 48_000, "paid": 1_000_000}
WINDOW_SECONDS = 61.0
REQUEST_TIMEOUT = 300.0

# Measured on 2026-12-17 (low detail): 66 per video frame, 264 per still,
# about 5 per second of (silent) audio, about 55 per question.
TOKENS_PER_FRAME = 66
TOKENS_PER_STILL = 264
TOKENS_PER_SECOND_AUDIO = 5
TOKENS_PER_QUESTION = 55
TOKENS_OVERHEAD = 400

RATE_LIMIT_WAITS = 12        # per request: about 10 minutes of waiting for the per-minute limit
SERVER_RETRIES = 4           # 500 / 502 / 503 / 504
NETWORK_RETRIES = 3          # no connection
BACKOFF_SECONDS = (5, 15, 30, 60)
DEFAULT_RATE_WAIT = 30.0     # when Google gives no wait hint with a 429


class Cancelled(Exception):
    """The user pressed Cancel."""


class Withdrawn(Exception):
    """The piece's episode was unticked or removed: it must not be sent."""


class DecisionError(RuntimeError):
    """A request that failed. kind says what the page should tell the user:
    "no-key", "bad-key", "region", "billing", "credit", "model", "daily-quota",
    "rate-limit", "offline", "server", "refused" (the piece itself was
    refused, e.g. too big) or "answer" (an answer we could not read).
    fatal: every other request would fail the same way, so the search stops."""

    FATAL = {"no-key", "bad-key", "region", "billing", "credit", "model", "daily-quota", "offline"}

    def __init__(self, kind, message, status=None, detail=""):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.detail = str(detail)[:600]

    @property
    def fatal(self):
        return self.kind in self.FATAL


# Plain words for each kind, with the way forward. Shown on the page as is.
MESSAGES = {
    "no-key": "No Gemini key saved. Paste your key in Settings, App Settings, Character Search.",
    "bad-key": "Google did not accept the Gemini key. Check it in Settings, or make a new one in Google AI Studio.",
    "region": ("Google does not offer the free Gemini tier where you are. Turn on billing for the key's project "
               "in Google AI Studio (a paid key), then search again."),
    "billing": ("Google needs billing on the key's project before it answers. Turn it on in Google AI Studio, "
                "then search again."),
    "credit": ("Your Gemini account is out of credit. Add credit in Google AI Studio, then press Search again. "
               "Finished parts are saved and will not be paid for again."),
    "model": ("Google's Gemini Decision 2 model is not available to this key right now. Try again later, or "
              "use the On this PC search."),
    "daily-quota": ("The key's daily Gemini limit is used up. Try again after it resets (midnight, Pacific time), "
                    "or use a paid key. Finished parts are saved and will not be paid for again."),
    "offline": ("No connection to Google. Check the internet connection, then press Search again. "
                "Finished parts are saved."),
    "server": "Google's service had a problem with this part. Press Search again to retry it.",
    "rate-limit": "Google kept refusing this part for its per-minute limit. Press Search again to retry it.",
    "refused": "Google refused this part of the episode.",
    "answer": "Google's answer for this part could not be read. Press Search again to retry it.",
}


def read_api_key(environ=None):
    environ = os.environ if environ is None else environ
    return str(environ.get(KEY_ENV) or "").strip()


def scrub(text, key):
    text = str(text)
    return text.replace(key, "***") if key else text


# -- request parts ---------------------------------------------------------------

def text_part(text):
    return {"type": "text", "text": text}


def image_part(data, mime="image/jpeg", detail="low"):
    return {"type": "image", "data": base64.b64encode(data).decode("ascii"), "mime_type": mime, "resolution": detail}


def video_part(data, fps=1, detail="low"):
    """A video piece. "processing" (frames per second) works for Decision 2
    although the Decisions docs do not list it (measured 2026-12-17)."""
    part = {"type": "video", "data": base64.b64encode(data).decode("ascii"), "mime_type": "video/mp4",
            "resolution": detail}
    if fps:
        part["processing"] = {"type": "static", "fps": fps}
    return part


def image_mime(path):
    suffix = Path(path).suffix.lower()
    return {".png": "image/png", ".webp": "image/webp", ".bmp": "image/bmp"}.get(suffix, "image/jpeg")


def planned_tokens(seconds, stills, questions, fps=1):
    """What one request is expected to cost, for the pacing window (corrected
    from Google's own count once it answers)."""
    frames = int(max(1.0, float(seconds)) * fps) + 1
    return int(frames * TOKENS_PER_FRAME + float(seconds) * TOKENS_PER_SECOND_AUDIO
               + stills * TOKENS_PER_STILL + questions * TOKENS_PER_QUESTION + TOKENS_OVERHEAD)


# -- answers ---------------------------------------------------------------------

def read_probability(answer):
    """The yes probability of one answer ({"noul": 0.93, "confidence": ...}).
    "confidence" is how sure the model is of its answer, NOT the yes
    probability, so it is never read. Raises ValueError."""
    if not isinstance(answer, dict):
        raise ValueError("answer is not an object")
    value = answer.get("noul")
    if isinstance(value, dict):
        value = value.get("probability", value.get("value"))
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"answer has no probability ({json.dumps(answer)[:120]})")
    value = float(value)
    if not 0.0 <= value <= 1.0:
        raise ValueError(f"probability {value} is outside 0 to 1")
    return value


def used_tokens(data, planned):
    usage = data.get("usage") if isinstance(data, dict) else None
    usage = usage if isinstance(usage, dict) else {}
    for name in ("total_input_tokens", "total_tokens"):
        value = usage.get(name)
        if isinstance(value, (int, float)) and value > 0:
            return int(value)
    return int(planned)


# -- errors ----------------------------------------------------------------------

def _error_object(text):
    try:
        error = json.loads(text).get("error")
    except (ValueError, AttributeError, TypeError):
        return {}
    return error if isinstance(error, dict) else {}


def error_message(text):
    error = _error_object(text)
    message = error.get("message") or error.get("status") or error.get("code")
    return str(message if message else text)[:300]


def is_daily_quota(text):
    """True when a 429 says a per-day quota is used up (new style code
    "quota_exceeded", or Google's QuotaFailure details naming a PerDay quota),
    as opposed to a per-minute limit that a short wait fixes."""
    error = _error_object(text)
    if not error:
        return "per day" in str(text).lower()
    if str(error.get("code", "")).lower() == "quota_exceeded":
        return True
    for detail in error.get("details") or []:
        if not isinstance(detail, dict):
            continue
        for violation in detail.get("violations") or []:
            if not isinstance(violation, dict):
                continue
            quota = f"{violation.get('quotaId', '')} {violation.get('quotaMetric', '')}".lower()
            if "perday" in quota or "per_day" in quota or "daily" in quota:
                return True
    message = str(error.get("message", "")).lower()
    return "perday" in message.replace(" ", "") or "daily" in message or "per day" in message


def classify(status, text):
    """The DecisionError kind for one refused request, from the HTTP status
    first, then Google's error code (new snake_case style or old status
    names), then the message. Returns (kind, retryable)."""
    error = _error_object(text)
    code = str(error.get("code", "")).lower()
    state = str(error.get("status", "")).upper()
    message = str(error.get("message", text)).lower()
    if 300 <= status < 400:
        # Google's API never redirects: a sign-in page or a proxy answered.
        return "offline", False
    if status == 402 or code == "payment_required" or ("credit" in message and "depleted" in message):
        # "Your prepayment credits are depleted": waiting never fixes it, whatever the status.
        return "credit", False
    if status == 429:
        if is_daily_quota(text):
            return "daily-quota", False
        return "rate-limit", True
    if status in (500, 502, 503, 504) or code in ("api_error", "service_unavailable", "deadline_exceeded"):
        return "server", True
    if status == 401 or code == "authentication" or state == "UNAUTHENTICATED":
        return "bad-key", False
    region_words = ("location", "country", "region", "territory")
    if status in (400, 403) and any(word in message for word in region_words) and "not supported" in message:
        return "region", False
    if status in (400, 403) and (code == "failed_precondition" or state == "FAILED_PRECONDITION"):
        if any(word in message for word in region_words):
            return "region", False
        return "billing", False
    if status == 403 or code == "permission_denied" or state == "PERMISSION_DENIED":
        return "bad-key", False
    if status == 400 and ("api key not valid" in message or "api_key_invalid" in message):
        return "bad-key", False
    if status == 404 or code in ("not_found", "model_not_found") or state == "NOT_FOUND":
        return "model", False
    return "refused", False


def retry_delay(status, headers, text, attempt):
    """Seconds to wait before retrying: Google's own hint (Retry-After or a
    RetryInfo retryDelay) first, else a back-off."""
    for name, value in (headers or {}).items():
        if str(name).lower() == "retry-after":
            try:
                return min(120.0, max(1.0, float(value)))
            except ValueError:
                pass
    for detail in _error_object(text).get("details") or []:
        if isinstance(detail, dict):
            delay = str(detail.get("retryDelay", ""))
            if delay.endswith("s"):
                try:
                    return min(120.0, max(1.0, float(delay[:-1])))
                except ValueError:
                    pass
    if status == 429:
        return DEFAULT_RATE_WAIT
    return float(BACKOFF_SECONDS[min(attempt, len(BACKOFF_SECONDS) - 1)])


# -- HTTPS -----------------------------------------------------------------------

class _Upload(io.BytesIO):
    """The request body. Calls on_uploaded once, when the last of it was
    handed to the connection: from then on we wait for Google's answer."""

    def __init__(self, data, on_uploaded):
        super().__init__(data)
        self.on_uploaded = on_uploaded

    def read(self, size=-1):
        chunk = super().read(size)
        if not chunk and self.on_uploaded:
            tell, self.on_uploaded = self.on_uploaded, None
            tell()
        return chunk


def _opener():
    """urllib without redirects: following one would send the key and the
    video to whatever address it names. A 3xx answer comes back as it is."""
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_args, **_kwargs):
            return None

    return urllib.request.build_opener(NoRedirect)


def default_post(body, key, timeout, on_uploaded=None):
    """POST the body; returns (status, headers, text). No connection raises OSError."""
    import urllib.error
    import urllib.request

    data = json.dumps(body).encode("utf-8")
    request = urllib.request.Request(URL, data=_Upload(data, on_uploaded), method="POST",
                                     headers={"x-goog-api-key": key, "Content-Type": "application/json",
                                              "Content-Length": str(len(data))})
    try:
        with _opener().open(request, timeout=timeout) as response:
            return response.status, dict(response.headers), response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as error:
        try:
            text = error.read().decode("utf-8", "replace")
        except OSError:
            text = ""
        return error.code, dict(error.headers or {}), text


# -- pacing ----------------------------------------------------------------------

class TokenWindow:
    """Tokens sent in the last WINDOW_SECONDS, shared through a small file so
    back-to-back jobs respect it too. Thread safe inside one job."""

    def __init__(self, budget, path=None, clock=time.time):
        self.budget = int(budget)
        self.path = Path(path) if path else None
        self.clock = clock
        self.lock = threading.Lock()
        self.items = self._load()

    def _load(self):
        if not self.path or not self.path.is_file():
            return []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            now = self.clock()
            return [[float(t), int(n)] for t, n in raw if now - float(t) < WINDOW_SECONDS]
        except (OSError, ValueError, TypeError):
            return []

    def _save(self):
        if not self.path:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_name(f"{self.path.name}.{os.getpid()}.part")
            temp.write_text(json.dumps(self.items), encoding="utf-8")
            for attempt in range(10):
                try:
                    os.replace(temp, self.path)
                    return
                except PermissionError:  # Windows: another job is reading it right now
                    time.sleep(0.02 * (attempt + 1))
            temp.unlink(missing_ok=True)
        except OSError:
            pass

    def _trim(self):
        now = self.clock()
        self.items = [item for item in self.items if now - item[0] < WINDOW_SECONDS]

    def try_reserve(self, tokens):
        """An entry (to correct later) when the tokens fit now, else the
        seconds until the oldest entry leaves the window."""
        with self.lock:
            self._trim()
            used = sum(n for _t, n in self.items)
            # A request bigger than the whole budget still goes, alone.
            if not self.items or used + tokens <= self.budget:
                entry = [self.clock(), int(tokens)]
                self.items.append(entry)
                self._save()
                return entry, 0.0
            oldest = min(t for t, _n in self.items)
            return None, max(0.2, WINDOW_SECONDS - (self.clock() - oldest))

    def correct(self, entry, tokens):
        with self.lock:
            entry[1] = int(tokens)
            self._save()

    def wait_seconds(self, tokens):
        with self.lock:
            self._trim()
            used = sum(n for _t, n in self.items)
            if not self.items or used + tokens <= self.budget:
                return 0.0
            oldest = min(t for t, _n in self.items)
            return max(0.2, WINDOW_SECONDS - (self.clock() - oldest))


class DecisionClient:
    """Sends requests with pacing, waits, retries and cancel. on_wait(reason,
    seconds) is called before every wait the user should know about:
    "pace" (our own per-minute pacing), "rate-limit" (Google said 429),
    "server" and "offline" (a retry after a failure)."""

    def __init__(self, key, window, cancelled=lambda: False, post=None, sleep=time.sleep, clock=time.monotonic,
                 on_wait=None, timeout=REQUEST_TIMEOUT, model=MODEL):
        self.key = key
        self.window = window
        self.cancelled = cancelled
        self.post = post or default_post
        self.sleep = sleep
        self.clock = clock
        self.on_wait = on_wait or (lambda reason, seconds: None)
        self.timeout = timeout
        self.model = model
        self.requests = 0
        self.tokens = 0
        self.lock = threading.Lock()

    def _check(self, withdrawn):
        if self.cancelled():
            raise Cancelled()
        if withdrawn():
            raise Withdrawn()

    def _wait(self, seconds, withdrawn):
        """Sleep in small steps so a cancel is noticed within 0.2 s."""
        end = self.clock() + float(seconds)
        while True:
            self._check(withdrawn)
            left = end - self.clock()
            if left <= 0:
                return
            self.sleep(min(0.2, left))

    def _reserve(self, planned, withdrawn, on_stage):
        told = False
        while True:
            self._check(withdrawn)
            entry, wait = self.window.try_reserve(planned)
            if entry is not None:
                return entry
            if not told:
                told = True
                on_stage("pacing", wait=round(wait, 1))
            self.on_wait("pace", wait)
            self._wait(min(wait, 5.0), withdrawn)

    def _post_once(self, body, on_stage):
        """One POST on a helper thread, so Cancel is noticed while it is in
        flight (checked every 0.1 s)."""
        outcome = {}
        # Only the real post can tell when the upload ends (tests hand in simpler ones).
        extra = {"on_uploaded": lambda: on_stage("waiting")} if self.post is default_post else {}

        def run():
            try:
                outcome["value"] = self.post(body, self.key, self.timeout, **extra)
            except Exception as error:  # noqa: BLE001 - reported by the caller
                outcome["error"] = error

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        while worker.is_alive():
            if self.cancelled():
                raise Cancelled()
            worker.join(0.1)
        return outcome

    def ask(self, parts, questions, planned, on_stage=None, withdrawn=lambda: False):
        """Returns the parsed answer (a dict). Raises DecisionError, Cancelled
        or Withdrawn. on_stage(name, **details) hears "pacing" (held back for
        the per-minute limit), "sending", "waiting" (sent, Google is working)
        and "retry" with its reason (key scrubbed) and wait. withdrawn() is
        asked right before every request, retries included: once it is true
        nothing more is sent. A request already on its way is left to finish."""
        on_stage = on_stage or (lambda name, **details: None)
        if not self.key:
            raise DecisionError("no-key", MESSAGES["no-key"])
        body = {"model": self.model, "input": parts, "questions": questions}
        rate_waits = server_tries = network_tries = 0
        while True:
            entry = self._reserve(planned, withdrawn, on_stage)
            on_stage("sending")
            try:
                self._check(withdrawn)
            except (Cancelled, Withdrawn):
                self.window.correct(entry, 0)
                raise
            outcome = self._post_once(body, on_stage)
            if "error" in outcome:
                network_tries += 1
                if network_tries > NETWORK_RETRIES:
                    raise DecisionError("offline", MESSAGES["offline"],
                                        detail=scrub(outcome["error"], self.key))
                delay = BACKOFF_SECONDS[network_tries - 1]
                on_stage("retry", kind="offline", reason=scrub(outcome["error"], self.key), wait=delay)
                self.on_wait("offline", delay)
                self._wait(delay, withdrawn)
                continue
            status, headers, text = outcome["value"]
            with self.lock:
                self.requests += 1
            if status == 200:
                try:
                    data = json.loads(text)
                except ValueError:
                    raise DecisionError("answer", MESSAGES["answer"], status, "not JSON") from None
                if not isinstance(data, dict) or not isinstance(data.get("answers"), dict):
                    raise DecisionError("answer", MESSAGES["answer"], status, scrub(text[:300], self.key))
                tokens = used_tokens(data, planned)
                self.window.correct(entry, tokens)
                with self.lock:
                    self.tokens += tokens
                return data
            # A refused request used no tokens.
            self.window.correct(entry, 0)
            kind, retryable = classify(status, text)
            detail = scrub(f"HTTP {status}: {error_message(text)}", self.key)
            if kind == "rate-limit" and rate_waits < RATE_LIMIT_WAITS:
                rate_waits += 1
                delay = retry_delay(status, headers, text, rate_waits - 1)
                on_stage("retry", kind=kind, reason=detail, wait=delay)
                self.on_wait("rate-limit", delay)
                self._wait(delay, withdrawn)
                continue
            if kind == "server" and retryable and server_tries < SERVER_RETRIES:
                delay = retry_delay(status, headers, text, server_tries)
                server_tries += 1
                on_stage("retry", kind=kind, reason=detail, wait=delay)
                self.on_wait("server", delay)
                self._wait(delay, withdrawn)
                continue
            message = MESSAGES.get(kind, MESSAGES["refused"])
            if kind == "refused":
                message = f"{MESSAGES['refused']} ({detail})"
            raise DecisionError(kind, message, status, detail)


# -- key check -------------------------------------------------------------------

def check_key(key, post=None, timeout=60.0):
    """One tiny text-only request to Decision 2 (about 100 tokens): proves
    the key, the model and the region at once. Returns (ok, kind, message)."""
    if not key:
        return False, "no-key", MESSAGES["no-key"]
    body = {
        "model": MODEL,
        "input": [text_part("The sky is blue.")],
        "questions": {"check": {"type": "noul", "instructions": "Is this sentence about the sky?"}},
    }
    offline = "No connection to Google. Check the internet connection, then try again."
    try:
        status, _headers, text = (post or default_post)(body, key, timeout)
    except Exception:  # noqa: BLE001 - no connection (the reason is not needed for the message)
        return False, "offline", offline
    if status == 200:
        try:
            data = json.loads(text)
            read_probability((data.get("answers") or {}).get("check"))
        except (ValueError, AttributeError):
            return False, "answer", "Google answered, but not in the expected way. Try again in a moment."
        return True, "ok", "The key works. Gemini Decision 2 answered."
    kind, _retryable = classify(status, text)
    if kind == "offline":
        return False, kind, offline
    if kind == "credit":
        return False, kind, "The key works, but its Gemini account is out of credit. Add credit in Google AI Studio."
    if kind == "rate-limit":
        return True, "rate-limit", "The key works, but its per-minute limit is busy right now."
    if kind == "daily-quota":
        return True, "daily-quota", "The key works, but its daily limit is used up. It resets at midnight, Pacific time."
    if kind == "refused":
        return False, kind, scrub(f"Google refused the check (HTTP {status}: {error_message(text)}).", key)
    return False, kind, MESSAGES[kind]
