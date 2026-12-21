"""Character Search's "Gemini (your key)" route: search episodes by sending
small numbered video pieces to Google's Gemini Decision 2.

The method was proven in experiments\\decision2-video (2026-12-17, Blue Box
S02E06): about 99 percent of a character's scenes found at the 0.50 cutoff.

Per episode:
1. The app's own scene detection gives the scenes (same times and padding as
   the local search, scenes.scene_windows).
2. The scenes are grouped into pieces of about 2 minutes, cut on scene
   boundaries. Each piece becomes a silent 854x480 video at 1 frame per
   second with an 80 pixel black band on top that reads "CLIP <number>".
   The caption is drawn BEFORE the fps filter: drawn after it, the pictures
   ran up to half a second ahead of the captions and wrong picks went from
   2 to 22. The episode is read with the NVIDIA card when that works for the
   file and in software otherwise, libx264 always (PieceBuilder). Finished
   pieces are kept and used again by later searches (PieceStore). The scenes'
   pictures for the grid are made in the same pass.
   At one picture per second a clip under about a second can fall between two
   pictures, and Gemini then guesses. The sent video pauses for one second in
   the middle of each such clip (held_clips); all other pictures stay the same.
   Shown live on 2026-12-22 (experiments\\decision2-short-clips): four of four
   clips nobody had seen before were seen, at about 67 tokens each.
3. A search is a list of up to 6 questions in any mix: characters (reference
   pictures, up to 4) and typed words. One request per piece carries every
   question the piece still needs: the reference pictures, the piece and one
   yes/no question per scene and question ("Is Person A on screen while the
   caption reads CLIP 37?", 'Does "close-up of eyes" describe what is on
   screen while the caption reads CLIP 37?'). The piece is uploaded and billed
   once, whatever the number of questions.
4. Answers are saved per piece AND per question, keyed by everything that
   changes them (episode content, the piece's scenes, the video settings, the
   model; the pictures' content or the words). The same search never uploads
   or pays again, a search that adds a question asks only that one, and a
   cancelled search resumes after the last finished piece.
5. Scenes go to the page as clip lines (the same shape as the local search,
   one score per question in "characters"), so the grid, preview and export
   work unchanged. Which scenes show is decided on the page (per-question
   filters and the strictness controls).

Request: {"searchId", "episodes": [{"episodeId", "episode", "scenes", "fps"}],
          "questions": [{"kind": "character", "id", "name", "images"} | {"kind": "text", "text"}],
          "clearShots": bool, "replayOnly": bool,
          "leftOut": [{"episodeId", "message"}] (episodes the shell could not hand over),
          "tier": "free" | "paid", "pieceSeconds", "crf", "cacheRoot", "stateRoot"}
          (older requests with "kind", "characters" and "query" are read too)
Lines: started, stage (where each piece is; the page's live status, and kept in
the app log), progress, wait, clip, piece-error, episode-error, done |
cancelled | error | search-error (a problem every piece would hit: no key, bad
key, region, daily limit, no connection).
Stdin, while it runs (JobToken.put): {"type": "drop-episode", "episodeId"}, no
further piece of that episode is sent; {"type": "resend"}, print the lines the
page needs once more.
"""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import cache, gemini_api
from .scenes import scene_windows

DEFAULT_PIECE_SECONDS = 118.0   # about 2 minutes: first results in about 20 s (see decision2-route-plan.md)
DEFAULT_CRF = 34
# Leans toward finding more: in the Blue Box test 0.30 found 108 of 110 and 167 of 167
# character clips and 11 of 11 typed "close-up of eyes" clips (0.50: 106, 166 and 10),
# for 2 to 5 more wrong picks per question. Only counts matches in the done line; the
# page's strictness controls decide what shows.
DEFAULT_CUTOFF = 0.3
WIDTH, HEIGHT, BAND = 854, 480, 80
PIECE_FPS = 1
MAX_QUESTIONS = 900              # Google allows 1,000 per request
TAIL_MERGE_SECONDS = 15.0        # a last piece shorter than this joins the one before it
MAX_CHARACTERS = 4               # Person A to D
MAX_QUESTIONS_PER_SEARCH = 6     # characters and typed questions together
MAX_PICTURES = 3                 # pictures sent per character
STILL_FLOOR = 0.05               # the slider's lowest value: scenes under it can never show
STILL_HEIGHT = 360
PROMPT_VERSION = "1"
PIECE_VERSION = 1                # raise it when pieces are made differently (only kept pieces, never saved answers)
PIECES_LIMIT_BYTES = 500 * 1024 * 1024   # kept pieces of all episodes: about 40 episodes of 12.5 MB
STALLED = "The video tool stopped responding."
LABELS = "ABCD"

INTRO = "Anime episode. The caption above the picture names the clip that is playing.\n"
RULES = ("Judge people by face, hair style, hair colour and eye colour; clothes, pose, lighting and distance may differ, "
         "and a view from behind counts. Other people with a similar hair colour are not the same person.\n")
CLEAR_PERSON = ("Count a person only when they are clearly visible on screen: not when only their hands, feet, a tiny "
                "far-away figure or a reflection can be seen.\n")
CLEAR_TEXT = "Answer yes only when it is clearly visible on screen, not when it is only hinted at, tiny or reflected.\n"

ASS_HEAD = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {WIDTH}
PlayResY: {HEIGHT + BAND}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: N,Arial,78,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,1,0,0,0,100,100,2,0,1,0,0,8,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


# -- light on the PC -------------------------------------------------------------
# The search runs while the user records or edits, so it never takes the whole
# processor: every ffmpeg runs below normal priority, at most TOOLS_AT_ONCE of
# them (pieces and scene pictures together), and only on half of the threads.

BELOW_NORMAL_PRIORITY = 0x0000_4000   # Windows BELOW_NORMAL_PRIORITY_CLASS
TOOLS_AT_ONCE = 2                     # one piece and one scene picture


def _own_process_mask():
    """(kernel32, this process, the threads it may run on as a bit mask)."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.GetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_size_t),
                                                ctypes.POINTER(ctypes.c_size_t)]
    kernel32.SetProcessAffinityMask.argtypes = [wintypes.HANDLE, ctypes.c_size_t]
    process = kernel32.GetCurrentProcess()
    allowed, system = ctypes.c_size_t(0), ctypes.c_size_t(0)
    if not kernel32.GetProcessAffinityMask(process, ctypes.byref(allowed), ctypes.byref(system)):
        raise OSError(ctypes.get_last_error(), "GetProcessAffinityMask failed")
    return kernel32, process, allowed.value


def light_mask(mask):
    """Half of the threads in `mask`, at least one. The highest numbered ones:
    whole cores stay free, and on processors with big and small cores the free
    ones are the big ones."""
    threads = [bit for bit in range(mask.bit_length()) if mask >> bit & 1]
    return sum(1 << bit for bit in threads[-max(1, len(threads) // 2):])


def keep_job_light():
    """Keep this process, and every ffmpeg it starts from now on (they inherit
    it), on half of the threads. Called once by the job program. Best effort:
    without it the priority and the thread counts below still apply."""
    if os.name != "nt":
        return
    try:
        kernel32, process, mask = _own_process_mask()
        if mask:
            kernel32.SetProcessAffinityMask(process, light_mask(mask))
    except (OSError, AttributeError):
        pass


def decode_threads():
    """Decoder threads for one ffmpeg: half of the PC's, at most 8."""
    return max(1, min(8, (os.cpu_count() or 4) // 2))


class JobToken:
    """Set once by Cancel; kills every live ffmpeg at once (the same shape as
    pipeline.CancelToken, without pulling in the local search's libraries).
    `slots` keeps pieces and scene pictures together within TOOLS_AT_ONCE."""

    def __init__(self):
        self._event = threading.Event()
        self.processes = set()
        self.slots = threading.Semaphore(TOOLS_AT_ONCE)
        self.dropped = set()            # episodes unticked or removed while the search runs
        self.resend = lambda: None      # set by the job (PageLines.resend)

    def put(self, command):
        """A JSON command from the shell's stdin (see the module docstring).
        Takes effect at once, also before the job has read its request."""
        if command.get("type") == "drop-episode":
            self.dropped.add(command.get("episodeId"))
        elif command.get("type") == "resend":
            self.resend()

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


class Stopped(Exception):
    """Another piece hit a problem that stops the whole search."""


class PageLines:
    """Prints the job's lines and remembers what the page builds its results
    from, so a page that was loaded again can get it once more (JobToken.resend).
    Only the newest progress of each episode and stage of each piece is kept,
    so a resend never moves the page's numbers back."""

    def __init__(self, emit):
        self.emit = emit
        self.lock = threading.Lock()
        self.kept = {}

    def __call__(self, line):
        kind = line.get("type")
        key = {
            "started": (kind,),
            "clip": (kind, line.get("episodeId"), line.get("clipId")),
            "progress": (kind, line.get("episodeId")),
            "stage": (kind, line.get("episodeId"), line.get("piece")),
            "piece-error": (kind, line.get("episodeId"), line.get("piece")),
            "episode-error": (kind, line.get("episodeId")),
        }.get(kind)
        with self.lock:
            if key:
                self.kept[key] = line
            self.emit(line)

    def resend(self):
        with self.lock:
            for line in self.kept.values():
                self.emit({**line, "resent": True})


# -- pieces ----------------------------------------------------------------------

def plan_pieces(windows, seconds=DEFAULT_PIECE_SECONDS, questions_per_scene=1):
    """Scenes (scene_windows) -> pieces: lists of consecutive scenes about
    `seconds` long (raw times), never more than MAX_QUESTIONS questions."""
    seconds = max(10.0, float(seconds))
    per_scene = max(1, int(questions_per_scene))
    pieces, current = [], []
    for window in windows:
        current.append(window)
        long_enough = current[-1]["sourceEnd"] - current[0]["sourceStart"] >= seconds
        full = (len(current) + 1) * per_scene > MAX_QUESTIONS
        if long_enough or full:
            pieces.append(current)
            current = []
    if current:
        last = pieces[-1] if pieces else None
        short = current[-1]["sourceEnd"] - current[0]["sourceStart"] < TAIL_MERGE_SECONDS
        if last is not None and short and (len(last) + len(current)) * per_scene <= MAX_QUESTIONS:
            last.extend(current)
        else:
            pieces.append(current)
    return pieces


def scene_number(window):
    return int(window["index"]) + 1


def ass_time(seconds):
    """Rounded down: rounded up, a caption started just after its scene's first
    frame, which then still carried the previous clip's number."""
    centi = max(0, int(float(seconds) * 100 + 1e-6))
    return f"{centi // 360000}:{centi // 6000 % 60:02d}:{centi // 100 % 60:02d}.{centi % 100:02d}"


def captions(piece):
    """The ASS file text: "CLIP <n>" over each scene's raw time inside the piece."""
    start = piece[0]["sourceStart"]
    lines = [f"Dialogue: 0,{ass_time(w['sourceStart'] - start)},{ass_time(w['sourceEnd'] - start)},N,,0,0,0,,CLIP {scene_number(w)}"
             for w in piece]
    return ASS_HEAD + "\n".join(lines) + "\n"


FIT = f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease,scale=trunc(iw/2)*2:trunc(ih/2)*2"
# The same size worked out on the graphics card, so only small frames are
# copied back from it (copying whole 1080p frames costs more than scaling).
# Written out, because scale_cuda's own "decrease" rounds 853 up to 854 where
# the software chain gives 852. Bilinear came closest to the software picture
# (43.4 dB; bicubic 41.9 and lanczos 41.5 leave small text too sharp).
GPU_FIT = (f"scale_cuda=w='trunc(min({WIDTH},round({HEIGHT}*iw/ih))/2)*2':h='trunc(min({HEIGHT},round({WIDTH}*ih/iw))/2)*2'"
           ":interp_algo=bilinear:format=nv12,hwdownload,format=nv12")
# "-hwaccel_output_format cuda" makes a card that cannot read the file an
# error (scale_cuda gets no card frames) instead of a silent software read.
GPU_READ = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
STILL_NAME = "still-%05d.jpg"


def still_time(scene):
    return (scene["start"] + scene["end"]) / 2


def piece_length(piece):
    """How much of the episode the piece covers, in seconds."""
    return piece[-1]["sourceEnd"] - piece[0]["sourceStart"]


HOLD_START_FRAMES = 2.5          # a raw start is the previous scene's last frame, plus rounding


def held_clips(piece):
    """The clips no picture is sure to show. Second k of the piece shows the
    last frame before k + 0.5, which is the clip's own when that moment lies
    between just after its raw start and its raw end (times from the piece's
    start; the first clip has no scene before it to be mistaken for)."""
    fps = piece[0].get("fps")
    fps = float(fps) if isinstance(fps, (int, float)) and math.isfinite(fps) and fps > 0 else 24.0
    start = piece[0]["sourceStart"]
    held = []
    for position, window in enumerate(piece):
        earliest = window["sourceStart"] - start + (HOLD_START_FRAMES / fps if position else 0.0)
        second = max(0, math.ceil(earliest - 0.5))
        if second + 0.5 > window["sourceEnd"] - start:
            held.append(window)
    return held


def sent_length(piece):
    """The length of the piece's video: what it covers plus a second per pause."""
    return piece_length(piece) + len(held_clips(piece))


def hold_filter(piece):
    """From the middle of each held clip on, everything comes a second later:
    the one frame per second filter fills the gap with the frame before it.
    Nothing at all for a piece without such clips."""
    start = piece[0]["sourceStart"]
    pauses = "+".join(f"gte(T,{still_time(scene) - start:.4f})" for scene in held_clips(piece))
    return f"setpts='PTS+({pauses})/TB'," if pauses else ""


def piece_filter(ass_name, piece, fit=FIT):
    """Letterboxed to 854x480 (4:3 episodes are not stretched), the band on
    top, the caption, THEN the pauses and one frame per second: a held picture
    keeps the caption of its clip."""
    return (f"{fit},setsar=1,"
            f"pad={WIDTH}:{HEIGHT + BAND}:({WIDTH}-iw)/2:{BAND}+({HEIGHT}-ih)/2:black,format=yuv420p,"
            f"subtitles={ass_name},{hold_filter(piece)}fps={PIECE_FPS}")


def stills_filter(times):
    """The first frame at or after each time (seconds into the piece): the
    same frame still_command gives."""
    picks = "+".join(f"gte(t,{t:.4f})*not(gte(prev_t,{t:.4f}))" for t in times)
    return f"select='{picks}',scale=-2:{STILL_HEIGHT}"


def piece_command(ffmpeg, episode, piece, ass_name, out_name, crf=DEFAULT_CRF, gpu=False, stills=()):
    """ffmpeg arguments for one piece. Run with cwd = the piece folder: the
    caption file is named without a path, because a Windows path inside the
    subtitles filter breaks on its colon.

    gpu=True reads the episode with the NVIDIA card's video decoder. This is
    an exception to the project's software-only seeking and cutting (AGENTS.md)
    for these throwaway pieces only, asked for by the user and checked on a
    whole episode (2026-12-19): the same source frame and the same clip number
    on every frame as the software read.

    stills: scenes of the piece whose picture is wanted too (STILL_NAME files,
    in order). The piece reads every frame anyway, so they cost almost nothing
    here, against one more ffmpeg with its own seek for each."""
    start = piece[0]["sourceStart"]
    length = piece_length(piece)
    if gpu:
        read, fit = ["-threads", "1", "-filter_threads", "1", *GPU_READ], GPU_FIT
    else:
        read, fit = ["-threads", str(decode_threads())], FIT
    # Reading stops just after the piece. The pictures' output gets no frame
    # after the last picture, so its own "-t" never ends it, and ffmpeg read on
    # to the end of the episode (measured: 190 against 34 processor seconds).
    command = [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", *read,
               "-ss", f"{start:.4f}", "-t", f"{length + 2:.4f}", "-i", str(episode)]
    if not stills:
        picture = ["-map", "0:v:0", "-vf", piece_filter(ass_name, piece, fit)]
    else:
        pick = stills_filter([still_time(scene) - start for scene in stills])
        # On the card both outputs share the small frames; in software the
        # pictures come from the full frame.
        graph = (f"[0:v:0]{fit},split=2[a][b];[a]{piece_filter(ass_name, piece, 'null')}[piece];[b]{pick}[stills]" if gpu else
                 f"[0:v:0]split=2[a][b];[a]{piece_filter(ass_name, piece)}[piece];[b]{pick}[stills]")
        command += ["-filter_complex", graph]
        picture = ["-map", "[piece]"]
    # Only the piece itself has the pauses: reading and the pictures keep the episode's time.
    command += ["-t", f"{sent_length(piece):.4f}", *picture, "-an", "-sn", "-dn",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", str(int(crf)), "-threads", str(min(4, decode_threads())),
                "-movflags", "+faststart", out_name]
    if stills:
        command += ["-t", f"{length:.4f}", "-map", "[stills]", "-fps_mode", "passthrough", "-q:v", "4", "-f", "image2",
                    STILL_NAME]
    return command


PROBE_FRAMES, PROBE_SIZE = 12, (64, 36)


def probe_command(ffmpeg, episode, at, out_name):
    """A short real read of this file with the card: PROBE_FRAMES tiny frames."""
    width, height = PROBE_SIZE
    return [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", "-threads", "1", *GPU_READ,
            "-ss", f"{max(0.0, at):.4f}", "-i", str(episode), "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"scale_cuda={width}:{height}:format=nv12,hwdownload,format=nv12",
            "-frames:v", str(PROBE_FRAMES), "-f", "rawvideo", out_name]


def still_command(ffmpeg, episode, at, out_path):
    return [ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", "-threads", str(min(4, decode_threads())),
            "-ss", f"{max(0.0, at):.4f}", "-i", str(episode),
            "-map", "0:v:0", "-frames:v", "1", "-vf", f"scale=-2:{STILL_HEIGHT}", "-q:v", "4", str(out_path)]


def child_env():
    """The environment for ffmpeg: never the key."""
    return {name: value for name, value in os.environ.items()
            if name not in (gemini_api.KEY_ENV, "GEMINI_API_KEY", "GOOGLE_API_KEY")}


def run_tool(command, token, cwd=None, timeout=900.0, halted=None, strict=False):
    """Run ffmpeg below normal priority, in one of the job's slots; returns
    stderr text on failure, None on success. strict: any error text is a
    failure, even when ffmpeg reports success. Raises gemini_api.Cancelled on
    cancel, and when `halted` says the search is stopping; both are looked at
    while it waits for a slot too."""
    stopping = halted or token.cancelled
    while not token.slots.acquire(timeout=0.05):
        if stopping():
            raise gemini_api.Cancelled()
    try:
        if stopping():
            raise gemini_api.Cancelled()
        return _run_tool(command, token, cwd, timeout, stopping, strict)
    finally:
        token.slots.release()


def _run_tool(command, token, cwd, timeout, stopping, strict):
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | (BELOW_NORMAL_PRIORITY if os.name == "nt" else 0)
    process = subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.PIPE, env=child_env(), creationflags=flags)
    try:
        from clip_cli import _tie_to_this_process

        _tie_to_this_process(process)
    except Exception:  # noqa: BLE001 - best effort: the app's job object also kills it
        pass
    token.processes.add(process)
    tail = []

    def drain():
        for raw in process.stderr:
            tail.append(raw.decode("utf-8", "replace"))
            del tail[:-40]

    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    started = time.monotonic()
    try:
        while process.poll() is None:
            if stopping():
                process.kill()
                raise gemini_api.Cancelled()
            if time.monotonic() - started > timeout:
                process.kill()
                return STALLED
            time.sleep(0.05)
    finally:
        token.processes.discard(process)
        reader.join(2)
    if stopping():
        raise gemini_api.Cancelled()
    message = "".join(tail).strip()
    if process.returncode == 0:
        return (message or None) if strict else None
    return message or f"exit code {process.returncode}"


def mp4_frames(data):
    """How many frames an mp4 holds, from its sample tables; 0 when it has
    none. The longest table is the video's: an episode with chapters gives its
    pieces a second, tiny track for them."""
    most, at = 0, data.find(b"stsz")
    while at >= 0:
        most = max(most, int.from_bytes(data[at + 12:at + 16], "big"))
        at = data.find(b"stsz", at + 4, data.find(b"mdat", at))    # the tables come before the pictures (faststart)
    return most


class PieceBuilder:
    """Builds pieces one at a time. Reads the episode with the NVIDIA card's
    video decoder when a short real read of that file works, and in software
    otherwise. A card that fails or hangs on a piece costs that piece nothing
    but time: the same piece is read again in software, into another file, and
    the episode stays on software after that. Two failed pieces, or one hang,
    and the card is left alone for the rest of the search."""

    PROBE_TIMEOUT = 20.0

    def __init__(self, ffmpeg, token, halted=None, log=lambda message: None, crf=DEFAULT_CRF):
        self.ffmpeg, self.token, self.halted, self.log, self.crf = ffmpeg, token, halted, log, crf
        self.episodes = {}          # episode path -> can the card read it
        self.gpu_off = False
        self.gpu_failures = 0
        self.built = self.on_gpu = 0

    def _run(self, command, folder, timeout, strict=False):
        return run_tool(command, self.token, cwd=str(folder), timeout=timeout, halted=self.halted, strict=strict)

    def gpu_reads(self, episode, at, folder):
        if self.gpu_off:
            return False
        if episode not in self.episodes:
            out = Path(folder) / "probe.raw"
            problem = self._run(probe_command(self.ffmpeg, episode, at, out.name), folder, self.PROBE_TIMEOUT, strict=True)
            width, height = PROBE_SIZE
            whole = out.is_file() and out.stat().st_size == PROBE_FRAMES * width * height * 3 // 2
            cache.remove_file(out)
            self.episodes[episode] = whole and problem is None
            self.gpu_off = problem == STALLED
            if problem:
                self.log(f"The graphics card can't read {episode}, using the processor: {problem[:300]}")
        return self.episodes[episode]

    def _gpu_problem(self, episode, piece, folder, stills, length):
        """None, or why the card's version of the piece must not be used. Any
        error text counts: after a decoder error ffmpeg can carry on with
        frames missing and still report success."""
        try:
            problem = self._run(piece_command(self.ffmpeg, episode, piece, "clips.ass", "piece-gpu.mp4", self.crf,
                                              gpu=True, stills=stills), folder, max(45.0, length / 2), strict=True)
            if problem:
                return problem
            frames = mp4_frames((folder / "piece-gpu.mp4").read_bytes())
            return None if frames >= length * PIECE_FPS - 1.5 else f"only {frames} frames for {length:.1f} s"
        except OSError as error:
            return str(error)

    def build(self, episode, piece, folder, stills=()):
        """(the piece's bytes, {scene index: picture bytes}) or raises
        ValueError with ffmpeg's message."""
        folder = Path(folder)
        (folder / "clips.ass").write_text(captions(piece), encoding="utf-8")
        start = piece[0]["sourceStart"]
        length = sent_length(piece)
        out = None
        if self.gpu_reads(episode, start, folder):
            problem = self._gpu_problem(episode, piece, folder, stills, length)
            if problem is None:
                out = folder / "piece-gpu.mp4"
                self.on_gpu += 1
            else:
                self.episodes[episode] = False
                self.gpu_failures += 1
                self.gpu_off = problem == STALLED or self.gpu_failures >= 2
                self.log(f"The graphics card failed at {start:.0f} s of {episode}, "
                         f"reading it with the processor: {problem[-300:]}")
                for path in folder.glob("still-*.jpg"):
                    cache.remove_file(path)
        if out is None:
            out = folder / "piece.mp4"
            problem = self._run(piece_command(self.ffmpeg, episode, piece, "clips.ass", out.name, self.crf,
                                              stills=stills), folder, 900.0)
            if problem:
                raise ValueError(problem)
        self.built += 1
        files = sorted(folder.glob("still-*.jpg"))
        pictures = {}
        # One picture per scene, in order; any other number cannot be matched
        # to scenes, so those pictures are made one by one instead (still_for).
        if len(files) == len(stills):
            pictures = {scene["index"]: path.read_bytes() for scene, path in zip(stills, files)
                        if cache.is_complete_jpeg(path)}
        return out.read_bytes(), pictures


class PieceStore:
    """Finished pieces, kept so another search on the same episode builds
    nothing: <scans root>\\<episode fingerprint>\\gemini-pieces\\<key>.<hash>.mp4

    That is inside the episode's saved scan folder, so the app's Clear cache
    and the offer after removing an episode delete them too. The key covers
    everything that shapes the video (never the questions); the hash in the
    name is the content's, so a damaged file is noticed and built again. The
    least recently used go first once all episodes' pieces pass `limit`."""

    def __init__(self, scans_root, limit=PIECES_LIMIT_BYTES):
        self.root = Path(scans_root)
        self.limit = limit
        self.lock = threading.Lock()
        self.in_use = set()         # keys being built, read or sent now

    @staticmethod
    def key(piece, crf):
        # The filter holds the pauses, so only a piece that has some gets another key.
        payload = json.dumps({
            "version": PIECE_VERSION, "scenes": [[w["index"], w["sourceStart"], w["sourceEnd"]] for w in piece],
            "video": video_settings_for(crf), "filter": piece_filter("clips.ass", piece), "captions": captions(piece),
        }, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]

    def folder(self, fingerprint):
        return self.root / fingerprint / "gemini-pieces"

    def load(self, fingerprint, key):
        """The piece's bytes, or None when it is missing or damaged."""
        for path in self.folder(fingerprint).glob(f"{key}.*.mp4"):
            try:
                data = path.read_bytes()
                if path.name == self._name(key, data):
                    os.utime(path)
                    return data
            except OSError:
                continue
            cache.remove_file(path)
        return None

    @staticmethod
    def _name(key, data):
        return f"{key}.{hashlib.sha256(data).hexdigest()[:16]}.mp4"

    def save(self, fingerprint, key, data):
        """Written under a temporary name, then renamed. A full disk is no
        problem for the search: the piece is simply not kept."""
        folder = self.folder(fingerprint)
        target = folder / self._name(key, data)
        with self.lock:
            try:
                cache.atomic_write_bytes(target, data, durable=True)
                cache.remove_leftovers(folder)
            except OSError:
                cache.remove_file(target.with_name(f"{target.name}.{os.getpid()}.part"))
            self._trim()

    def _trim(self):
        files = []
        for path in self.root.glob("*/gemini-pieces/*.mp4"):
            try:
                info = path.stat()
            except OSError:
                continue
            files.append((info.st_mtime, info.st_size, path))
        total = sum(size for _used, size, _path in files)
        for _used, size, path in sorted(files, key=lambda item: item[0]):
            if total <= self.limit:
                return
            if path.name.split(".")[0] in self.in_use:
                continue
            try:
                path.unlink()       # Windows refuses while another search reads it
                total -= size
            except OSError:
                continue


# -- questions -------------------------------------------------------------------

def clean_query(text):
    return " ".join(str(text or "").replace('"', "'").split())[:200]


def question_list(request):
    """The request's questions, in the search's order: {"kind": "character",
    "id", "name", "images"} or {"kind": "text", "text"}. Requests from before
    mixed searches (one "kind" with "characters" or "query") are read too."""
    raw = request.get("questions")
    if raw is None:
        if request.get("kind") == "text":
            raw = [{"kind": "text", "text": request.get("query")}]
        else:
            raw = [{**dict(c or {}), "kind": "character"} for c in request.get("characters") or []]
    return list(raw or [])


def question_key(kind, what, clear):
    """Everything about one question that changes its answers (the episode,
    the piece and the video settings are in the piece key)."""
    payload = json.dumps({"model": gemini_api.MODEL, "prompt": PROMPT_VERSION, "kind": kind, "clear": bool(clear),
                          **what}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def prepare_questions(raw, clear):
    """The questions as the job needs them: a character's pictures (the first
    MAX_PICTURES, their bytes and content hash) or the cleaned words, each with
    the key its saved answers go under. The same question twice is asked once."""
    questions = []
    for number, item in enumerate(raw):
        item = dict(item or {})
        if item.get("kind") == "text":
            text = clean_query(item.get("text"))
            if not text:
                raise ValueError(f"Question {number + 1} has no words.")
            question = {"kind": "text", "text": text, "name": text}
            what = {"text": text}
        else:
            pictures = []
            for path in list(item.get("images") or [])[:MAX_PICTURES]:
                data = Path(path).read_bytes()
                pictures.append({"path": str(path), "data": data, "hash": hashlib.sha256(data).hexdigest(),
                                 "mime": gemini_api.image_mime(path)})
            if not pictures:
                raise ValueError(f"Question {number + 1} has no picture.")
            question = {"kind": "character", "id": str(item.get("id") or ""), "pictures": pictures,
                        "name": str(item.get("name") or "").strip() or f"Character {number + 1}"}
            what = {"pictures": [p["hash"] for p in pictures]}
        question["key"] = question_key(question["kind"], what, clear)
        questions.append(question)
    if not 1 <= len(questions) <= MAX_QUESTIONS_PER_SEARCH:
        raise ValueError(f"A Gemini search takes 1 to {MAX_QUESTIONS_PER_SEARCH} questions.")
    if len({q["key"] for q in questions if q["kind"] == "character"}) > MAX_CHARACTERS:
        raise ValueError(f"A Gemini search takes up to {MAX_CHARACTERS} characters.")
    return questions


def unique_questions(questions):
    seen, unique = set(), []
    for question in questions:
        if question["key"] not in seen:
            seen.add(question["key"])
            unique.append(question)
    return unique


def ask_plan(asked):
    """One request's questions with their id prefix and label: characters are
    Person A, B... in the order asked (p0, p1...), typed questions t0, t1..."""
    plan, people, texts = [], 0, 0
    for question in unique_questions(asked):
        if question["kind"] == "character":
            plan.append((question, f"p{people}", f"Person {LABELS[people]}"))
            people += 1
        else:
            plan.append((question, f"t{texts}", None))
            texts += 1
    return plan


def build_questions(piece, plan):
    """Every question of the request for every scene of the piece."""
    questions = {}
    for scene in piece:
        n = scene_number(scene)
        for question, prefix, label in plan:
            if question["kind"] == "character":
                text = f"Is {label} on screen while the caption reads CLIP {n}?"
            else:
                text = f'Does "{question["text"]}" describe what is on screen while the caption reads CLIP {n}?'
            questions[f"{prefix}_{n}"] = {"type": "noul", "instructions": text}
    return questions


def build_parts(video, plan, clear=False):
    """The reference pictures of the characters asked, the intro, the piece,
    then the rules (the people rules only when a character is asked)."""
    parts = []
    people = [(question, label) for question, _prefix, label in plan if question["kind"] == "character"]
    for question, label in people:
        plural = "s" if len(question["pictures"]) > 1 else ""
        parts.append(gemini_api.text_part(f"Reference photo{plural} of {label}:\n"))
        parts += [gemini_api.image_part(p["data"], p["mime"]) for p in question["pictures"]]
    parts.append(gemini_api.text_part(INTRO))
    parts.append(gemini_api.video_part(video, fps=PIECE_FPS))
    rules = RULES + (CLEAR_PERSON if clear else "") if people else ""
    if clear and any(question["kind"] == "text" for question, _prefix, _label in plan):
        rules += CLEAR_TEXT
    if rules:
        parts.append(gemini_api.text_part(rules))
    return parts


def video_settings_for(crf):
    """What a piece looks like. Part of every saved answer's name: never add
    how it was made (which decoder, how many threads), or every answer already
    saved is asked and paid for again."""
    return {"width": WIDTH, "height": HEIGHT, "band": BAND, "fps": PIECE_FPS, "crf": crf,
            "detail": "low", "codec": "libx264"}


def piece_key(fingerprint, piece, video_settings, held=()):
    """The piece as Google sees it: the episode's content, the scenes, the
    video settings and the clips it pauses on (`held`; a piece without any
    keeps the name it had before there were pauses). Its answers are saved per
    question under it."""
    what = {
        "model": gemini_api.MODEL, "prompt": PROMPT_VERSION, "episode": fingerprint,
        "scenes": [[w["index"], w["sourceStart"], w["sourceEnd"]] for w in piece],
        "video": video_settings,
    }
    if held:
        what["held"] = [scene_number(w) for w in held]
    payload = json.dumps(what, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]


# -- answers ---------------------------------------------------------------------

def normalise_answers(raw):
    """{question id: probability} from the API's answers; unreadable answers left out."""
    answers = {}
    for qid, answer in (raw or {}).items():
        try:
            answers[str(qid)] = round(gemini_api.read_probability(answer), 6)
        except ValueError:
            continue
    return answers


def split_answers(piece, plan, answers):
    """{question key: {scene number (text): probability}} from one request's
    answers. A scene without a readable answer is left out (asked again next
    time)."""
    by_question = {}
    for question, prefix, _label in plan:
        scenes = {}
        for scene in piece:
            n = scene_number(scene)
            value = answers.get(f"{prefix}_{n}")
            if value is not None:
                scenes[str(n)] = value
        by_question[question["key"]] = scenes
    return by_question


def is_complete(piece, scenes):
    """True when a question has an answer for every scene of the piece."""
    return scenes is not None and all(str(scene_number(scene)) in scenes for scene in piece)


def scene_results(piece, questions, by_question):
    """[(scene window, [score per question])] for one piece, in the search's
    question order; None where a question has no answer for the scene yet."""
    results = []
    for scene in piece:
        n = str(scene_number(scene))
        results.append((scene, [(by_question.get(question["key"]) or {}).get(n) for question in questions]))
    return results


class AnswerStore:
    """Saved answers, one file per piece and question:
    <root>\\answers\\<episode fingerprint>\\<piece key>\\<question key>.json
    holding {scene number: probability}. A search that adds a question finds
    the others' answers here and asks only the new one."""

    def __init__(self, root):
        self.root = Path(root)

    def path(self, fingerprint, piece, question):
        return self.root / "answers" / fingerprint / piece / f"{question}.json"

    def load(self, fingerprint, piece, question):
        saved = cache.read_json(self.path(fingerprint, piece, question))
        if isinstance(saved, dict) and saved.get("version") == 2 and isinstance(saved.get("answers"), dict):
            return {str(n): float(v) for n, v in saved["answers"].items() if isinstance(v, (int, float))}
        return None

    def save(self, fingerprint, piece, question, answers, tokens):
        cache.atomic_write_json(self.path(fingerprint, piece, question), {
            "version": 2, "model": gemini_api.MODEL, "answers": answers, "tokens": int(tokens),
            "savedAt": round(time.time(), 1),
        }, durable=True)


# -- the job ---------------------------------------------------------------------

def default_root():
    from amv_audio.config import STATE_DIR

    return Path(STATE_DIR) / "character_search_gemini"


def process_running(pid):
    """Whether a process with this number runs. When Windows does not say, yes."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    # Never os.kill here: on Windows it ends the process, whatever the signal.
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel32.WaitForSingleObject.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel32.OpenProcess(0x00100000, False, pid)   # SYNCHRONIZE
    if not handle:
        return ctypes.get_last_error() != 87                # ERROR_INVALID_PARAMETER: no such process
    try:
        return kernel32.WaitForSingleObject(handle, 0) != 0  # 0: it has ended
    finally:
        kernel32.CloseHandle(handle)


def remove_stale_work(work_root):
    """Removes the work folders ("<process number>-<time>") of jobs that ended
    without tidying up, because the app was closed in the middle of a search.
    A folder whose job still runs, and anything else in there, is left alone.
    Saved answers and kept videos live elsewhere."""
    try:
        folders = [entry for entry in Path(work_root).iterdir() if re.fullmatch(r"\d{1,9}-\d+", entry.name)]
    except OSError:
        return 0
    removed = 0
    for folder in folders:
        try:
            if folder.is_dir() and not process_running(int(folder.name.split("-")[0])):
                shutil.rmtree(folder)
                removed += 1
        except OSError:
            continue  # in use after all, or gone: the next search looks again
    return removed


class _Episode:
    def __init__(self, item):
        self.id = item.get("episodeId")
        self.path = item.get("episode")
        self.fps = item.get("fps")
        self.windows = scene_windows(item.get("scenes") or [], self.fps)
        for window in self.windows:
            window["fps"] = self.fps
        self.fingerprint = None
        self.pieces = []
        self.done = 0
        self.total = len(self.windows)


def run_gemini_search(request, emit, token=None, post=None, sleep=time.sleep, clock=time.monotonic,
                      wall=time.time, ffmpeg=None, environ=None):
    """Returns the exit code: 0 done, 1 error, 2 cancelled."""
    started = clock()
    token = token or JobToken()
    emit = PageLines(emit)
    token.resend = emit.resend
    search_id = request.get("searchId") if isinstance(request, dict) else None
    key = gemini_api.read_api_key(environ)
    counts = {"scored": 0, "matches": 0, "pieces": 0, "replayed": 0, "failed": 0, "unanswered": 0, "reused": 0}
    counts_lock = threading.Lock()
    stop = {"error": None}
    work = None

    def elapsed():
        return round(clock() - started, 2)

    def stage(name, episode=None, index=None, **details):
        """Where the search is: "ready" (how much is left to ask), then per
        piece "building", "built" or "kept" (made by an earlier search),
        "pacing", "sending", "waiting" (for Google's answer), "retry",
        "reading" and "finished", "failed" or "dropped". Never holds the key."""
        where = {} if episode is None else {"episodeId": episode.id, "piece": index + 1}
        details = {k: gemini_api.scrub(v, key) if isinstance(v, str) else v for k, v in details.items()}
        emit({"type": "stage", "searchId": search_id, "stage": name, "at": elapsed(), **where, **details})

    try:
        if not isinstance(request, dict):
            raise ValueError("The search request must be a JSON object.")
        clear = bool(request.get("clearShots"))
        questions = prepare_questions(question_list(request), clear)
        replay_only = bool(request.get("replayOnly"))
        tier = "paid" if request.get("tier") == "paid" else "free"
        seconds = float(request.get("pieceSeconds") or DEFAULT_PIECE_SECONDS)
        crf = int(request.get("crf") or DEFAULT_CRF)
        root = Path(request.get("stateRoot") or default_root())
        remove_stale_work(root / "work")
        scans_root = Path(request.get("cacheRoot") or cache.default_root())
        store = AnswerStore(root)
        video_settings = video_settings_for(crf)

        episodes = []
        problems = [(item.get("episodeId"), str(item.get("message"))) for item in request.get("leftOut") or []]
        for item in list(request.get("episodes") or []):
            episode = _Episode(item)
            try:
                if not episode.path or not Path(episode.path).is_file():
                    raise FileNotFoundError("The episode file is missing. Was it moved or renamed?")
                if not episode.windows:
                    raise ValueError("The episode has no scenes.")
                episode.fingerprint = cache.content_fingerprint(episode.path)
            except (OSError, ValueError) as error:
                problems.append((episode.id, str(error)))
                continue
            # Planned for the most questions a search can hold, so the pieces (and
            # their saved answers) stay the same when questions are added.
            episode.pieces = plan_pieces(episode.windows, seconds, MAX_QUESTIONS_PER_SEARCH)
            episodes.append(episode)
        total_pieces = sum(len(e.pieces) for e in episodes)
        emit({"type": "started", "searchId": search_id, "route": "gemini", "episodeCount": len(episodes),
              "pieceCount": total_pieces, "pieceSeconds": seconds, "defaultThreshold": DEFAULT_CUTOFF,
              "questions": len(questions), "replayOnly": replay_only,
              "episodes": [{"episodeId": e.id, "scenes": e.total, "pieces": len(e.pieces)} for e in episodes]})
        # After "started": the page starts a run's problems from nothing there.
        for episode_id, message in problems:
            emit({"type": "episode-error", "searchId": search_id, "episodeId": episode_id, "message": message})

        tool = ffmpeg
        stills_lock = threading.Lock()

        def find_ffmpeg():
            nonlocal tool
            if tool is None:
                from .frames import find_tool

                tool = find_tool("ffmpeg")
            return tool

        def still_path(episode, scene):
            return (scans_root / episode.fingerprint / "gemini-stills"
                    / f"{cache.clip_key(scene['start'], scene['end'])}.jpg")

        def still_for(episode, scene):
            """The scene's still (made once, kept with the episode's saved
            scan, whatever the search). Normally it was made with the piece."""
            out = still_path(episode, scene)
            if cache.is_complete_jpeg(out):
                return str(out)
            out.parent.mkdir(parents=True, exist_ok=True)
            temp = out.with_name(f"{out.stem}.{os.getpid()}.{threading.get_ident()}.part.jpg")
            problem = run_tool(still_command(find_ffmpeg(), episode.path, still_time(scene), temp), token, timeout=120)
            if problem or not cache.is_complete_jpeg(temp):
                cache.remove_file(temp)
                return ""
            with stills_lock:
                os.replace(temp, out)
            return str(out)

        def report(episode, index, by_question, cached, final=True):
            """Clip lines for one piece: one score per question, in the search's
            order ("characters" holds them, the line shape of the local search;
            null where a question has no answer yet). Then, once the piece is
            final, the episode's progress."""
            piece = episode.pieces[index]
            for scene, scores in scene_results(piece, questions, by_question):
                answered = [score for score in scores if score is not None]
                if final and len(answered) < len(scores):
                    with counts_lock:
                        counts["unanswered"] += 1
                if not answered:
                    continue
                best = max(answered)
                still = still_for(episode, scene) if best >= STILL_FLOOR else ""
                emit({"type": "clip", "searchId": search_id, "episodeId": episode.id, "clipId": scene["id"],
                      "sceneIndex": scene["index"], "start": scene["start"], "end": scene["end"],
                      "sourceStart": scene["sourceStart"], "sourceEnd": scene["sourceEnd"], "fps": scene.get("fps"),
                      "score": round(best, 6),
                      "characters": [{"score": None if s is None else round(s, 6)} for s in scores],
                      "status": "scored", "still": still, "stills": [], "cached": cached,
                      "detail": {"route": "gemini", "piece": index + 1}})
                if final:
                    with counts_lock:
                        counts["scored"] += 1
                        if best >= DEFAULT_CUTOFF:
                            counts["matches"] += 1
            if not final:
                return
            with counts_lock:
                episode.done += len(piece)
                counts["pieces"] += 1
                done, total = episode.done, episode.total
                pieces_done = counts["pieces"]
            emit({"type": "progress", "searchId": search_id, "episodeId": episode.id, "stage": "gemini",
                  "done": min(done, total), "total": total, "percent": round(100.0 * min(done, total) / total, 1),
                  "piecesDone": pieces_done, "pieces": total_pieces, "elapsedSeconds": elapsed()})

        # 1. Saved answers, per piece and question: shown at once, nothing
        # sent. A piece missing only some questions shows what it has now and
        # asks for the rest below. Stills a cleared cache lost are made again.
        todo, replays, partial = [], [], []
        for episode in episodes:
            for index, piece in enumerate(episode.pieces):
                held = held_clips(piece)
                saved_key = piece_key(episode.fingerprint, piece, video_settings, held)
                saved = {}
                for question in unique_questions(questions):
                    answers = store.load(episode.fingerprint, saved_key, question["key"])
                    if answers is None and held:
                        # Asked and paid for before there were pauses: it still counts, and is never
                        # asked again without the user wanting it.
                        answers = store.load(episode.fingerprint, piece_key(episode.fingerprint, piece, video_settings),
                                             question["key"])
                    if answers is not None:
                        saved[question["key"]] = answers
                missing = [q for q in unique_questions(questions) if not is_complete(piece, saved.get(q["key"]))]
                if not missing:
                    replays.append((episode, index, saved, True))
                elif replay_only:
                    replays.append((episode, index, saved, False))
                else:
                    todo.append((episode, index, saved_key, saved, missing))
                    if saved:
                        partial.append((episode, index, saved))
        if replays or partial:
            def replay(item, final):
                if token.cancelled():
                    raise gemini_api.Cancelled()
                report(item[0], item[1], item[2], True, final)

            jobs = [(item, True) for item in replays] + [(item, False) for item in partial]
            with ThreadPoolExecutor(max_workers=3) as pool:
                for future in [pool.submit(replay, item, final) for item, final in jobs]:
                    future.result()
            counts["replayed"] = sum(1 for item in replays if item[3])

        # 2. The rest: build, ask, save, show. Building runs a few pieces ahead
        # of the answers; the token window sets the pace.
        client = builder = None
        if todo:
            if not key:
                raise gemini_api.DecisionError("no-key", gemini_api.MESSAGES["no-key"])
            find_ffmpeg()
            work = root / "work" / f"{os.getpid()}-{int(wall())}"
            work.mkdir(parents=True, exist_ok=True)
            last_wait = {"reason": None, "at": 0.0}
            wait_lock = threading.Lock()

            def on_wait(reason, wait_seconds):
                now = clock()
                with wait_lock:
                    if last_wait["reason"] == reason and now - last_wait["at"] < 2.0:
                        return
                    last_wait.update(reason=reason, at=now)
                emit({"type": "wait", "searchId": search_id, "reason": reason, "seconds": round(wait_seconds, 1)})

            def halted():
                return token.cancelled() or stop["error"] is not None

            def halt(error):
                """A problem every piece would hit: stop the others now (a
                piece being built sees it through `halted`). Scene pictures of
                pieces already answered are still finished."""
                with counts_lock:
                    if not isinstance(stop["error"], gemini_api.DecisionError):
                        stop["error"] = error

            window = gemini_api.TokenWindow(gemini_api.TOKEN_BUDGET[tier], root / "minute-window.json", clock=wall)
            client = gemini_api.DecisionClient(key, window, cancelled=halted, post=post, sleep=sleep,
                                               clock=clock, on_wait=on_wait)
            # One piece at a time: in software ffmpeg spreads it over the job's
            # threads itself, and the card never gets more than one read.
            builders = threading.Lock()
            builder = PieceBuilder(find_ffmpeg(), token, halted, lambda message: emit({"type": "log", "message": message}),
                                   crf)
            pieces_kept = PieceStore(scans_root)
            senders = 6 if tier == "paid" else 4
            stage("ready", toAsk=len(todo), saved=len(replays), pieces=total_pieces, tier=tier)

            def piece_video(episode, index, folder, kept_key):
                """The piece's video: kept from an earlier search, or built now
                (with the pictures its scenes do not have yet) and kept."""
                piece = episode.pieces[index]
                video = pieces_kept.load(episode.fingerprint, kept_key)
                if video is not None:
                    with counts_lock:
                        counts["reused"] += 1
                    stage("kept", episode, index, bytes=len(video))
                    return video
                with builders:
                    if halted():
                        raise Stopped()
                    if episode.id in token.dropped:
                        raise gemini_api.Withdrawn()
                    stage("building", episode, index)
                    build_started = clock()
                    wanted = [scene for scene in piece if not cache.is_complete_jpeg(still_path(episode, scene))]
                    on_gpu = builder.on_gpu
                    video, pictures = builder.build(episode.path, piece, folder, wanted)
                    stage("built", episode, index, seconds=round(clock() - build_started, 2), bytes=len(video),
                          device="gpu" if builder.on_gpu > on_gpu else "cpu")
                pieces_kept.save(episode.fingerprint, kept_key, video)
                for scene in wanted:
                    if scene["index"] in pictures:
                        try:
                            cache.atomic_write_bytes(still_path(episode, scene), pictures[scene["index"]])
                        except OSError:
                            break   # still_for tries again, and the scene shows without a picture if it can't
                return video

            def one_piece(task):
                try:
                    return piece_job(task)
                except gemini_api.DecisionError as error:
                    if error.fatal:
                        halt(error)
                    raise

            def piece_job(task):
                episode, index, saved_key, saved, missing = task
                piece = episode.pieces[index]

                def withdrawn():
                    return episode.id in token.dropped

                if token.cancelled():
                    raise gemini_api.Cancelled()
                if stop["error"] is not None:
                    raise Stopped()
                if withdrawn():
                    raise gemini_api.Withdrawn()
                folder = work / f"{episode.fingerprint[:12]}-{index:03d}"
                folder.mkdir(parents=True, exist_ok=True)
                kept_key = pieces_kept.key(piece, crf)
                pieces_kept.in_use.add(kept_key)    # never removed for space while it is read or sent
                try:
                    try:
                        video = piece_video(episode, index, folder, kept_key)
                    except ValueError as problem:
                        raise gemini_api.DecisionError("refused", "This part of the episode could not be read.",
                                                       detail=f"{str(problem)[-450:]} ({episode.path})") from None
                    if stop["error"] is not None:
                        raise Stopped()
                    # One request for every question this piece still needs: the
                    # piece is uploaded and billed once, whatever their number.
                    plan = ask_plan(missing)
                    asked = build_questions(piece, plan)
                    stills = sum(len(q["pictures"]) for q, _prefix, _label in plan if q["kind"] == "character")
                    planned = gemini_api.planned_tokens(sent_length(piece), stills, len(asked), PIECE_FPS)
                    ask_started = clock()
                    data = client.ask(build_parts(video, plan, clear), asked, planned, withdrawn=withdrawn,
                                      on_stage=lambda name, **details: stage(name, episode, index, **details))
                    stage("reading", episode, index, seconds=round(clock() - ask_started, 2),
                          tokens=gemini_api.used_tokens(data, planned))
                    fresh = split_answers(piece, plan, normalise_answers(data.get("answers")))
                    if not any(fresh.values()):
                        raise gemini_api.DecisionError("answer", gemini_api.MESSAGES["answer"])
                    share = gemini_api.used_tokens(data, planned) / len(plan)
                    by_question = dict(saved)
                    for asked_key, scenes in fresh.items():
                        if not scenes:
                            continue
                        by_question[asked_key] = {**(saved.get(asked_key) or {}), **scenes}
                        store.save(episode.fingerprint, saved_key, asked_key, by_question[asked_key], share)
                finally:
                    pieces_kept.in_use.discard(kept_key)
                    shutil.rmtree(folder, ignore_errors=True)
                report(episode, index, by_question, False)
                stage("finished", episode, index)

            def piece_failed(episode, index, kind, message, reason):
                """One piece's failure: the reason for the app log, a plain
                message for the page. The search goes on without it."""
                piece = episode.pieces[index]
                with counts_lock:
                    counts["failed"] += 1
                    counts["unanswered"] += len(piece)
                stage("failed", episode, index, kind=kind, reason=str(reason) or message)
                emit({"type": "piece-error", "searchId": search_id, "episodeId": episode.id, "piece": index + 1,
                      "from": piece[0]["sourceStart"], "to": piece[-1]["sourceEnd"], "kind": kind, "message": message})

            with ThreadPoolExecutor(max_workers=senders) as pool:
                futures = [(task, pool.submit(one_piece, task)) for task in todo]
                for (episode, index, *_rest), future in futures:
                    try:
                        future.result()
                    except Stopped:
                        continue
                    except gemini_api.Withdrawn:
                        stage("dropped", episode, index)
                        continue
                    except gemini_api.Cancelled:
                        with counts_lock:
                            if stop["error"] is None:
                                stop["error"] = "cancelled"
                        continue
                    except gemini_api.DecisionError as error:
                        if error.fatal or stop["error"] is not None:
                            continue  # the search is stopping (reported once, below)
                        piece_failed(episode, index, error.kind,
                                     error.args[0] if error.args else gemini_api.MESSAGES["refused"], error.detail)
                    except Exception as error:  # noqa: BLE001 - one broken piece never ends the batch
                        if stop["error"] is not None:
                            continue
                        piece_failed(episode, index, "refused",
                                     f"This part could not be checked: {gemini_api.scrub(error, key)}",
                                     f"{type(error).__name__}: {error}")
            if token.cancelled() or stop["error"] == "cancelled":
                raise gemini_api.Cancelled()
            if isinstance(stop["error"], gemini_api.DecisionError):
                raise stop["error"]

        emit({"type": "done", "searchId": search_id, "route": "gemini", "scored": counts["scored"],
              "matchesAtDefault": counts["matches"], "questions": len(questions),
              "pieces": total_pieces, "replayedPieces": counts["replayed"],
              "failedPieces": counts["failed"], "unanswered": counts["unanswered"],
              "requests": client.requests if client else 0, "tokens": client.tokens if client else 0,
              "builtPieces": builder.built if builder else 0, "gpuPieces": builder.on_gpu if builder else 0,
              "reusedPieces": counts["reused"],
              "elapsedSeconds": elapsed()})
        return 0
    except gemini_api.Cancelled:
        token.cancel()
        emit({"type": "cancelled", "searchId": search_id, "scoredSoFar": counts["scored"], "elapsedSeconds": elapsed()})
        return 2
    except gemini_api.DecisionError as error:
        stage("stopped", kind=error.kind, reason=error.detail or str(error))
        emit({"type": "search-error", "searchId": search_id, "code": error.kind,
              "message": error.args[0] if error.args else gemini_api.MESSAGES.get(error.kind, "The search failed."),
              "scoredSoFar": counts["scored"]})
        return 1
    except Exception as error:  # noqa: BLE001 - reported to the page as one error line
        emit({"type": "error", "searchId": search_id, "message": gemini_api.scrub(error, key) or type(error).__name__})
        return 1
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


def run_key_check(emit, post=None, environ=None):
    ok, kind, message = gemini_api.check_key(gemini_api.read_api_key(environ), post=post)
    emit({"type": "key-check", "ok": ok, "code": kind, "message": message})
    return 0 if ok else 1
