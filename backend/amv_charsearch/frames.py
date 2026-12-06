"""Frame sampling plan and the ffmpeg chunk reader.

Clips are sampled at 25 / 50 / 75 percent by default because scene cuts
bleed 1 to 3 frames at clip edges.
"""

import queue
import re
import subprocess
import threading

import numpy as np

_PTS = re.compile(r"pts_time:\s*([-0-9.eE+]+)")

DEFAULT_POSITIONS = (0.25, 0.5, 0.75)
DEFAULT_FRAME_HEIGHT = 720


def sample_times(start, end, positions=DEFAULT_POSITIONS):
    start, end = float(start), float(end)
    if end <= start:
        raise ValueError(f"Clip end ({end}) must be after its start ({start}).")
    if not positions:
        raise ValueError("At least one sample position is needed.")
    times = []
    for position in positions:
        position = float(position)
        if not 0.0 <= position <= 1.0:
            raise ValueError(f"Sample position {position} must be between 0 and 1.")
        times.append(round(start + (end - start) * position, 6))
    return times


def plan_chunks(targets, max_gap=6.0, max_targets=48):
    """Group sample times into decode chunks.

    targets: list of (time, tag) in any order. One ffmpeg seeks to the start
    of each chunk and decodes forward, picking the wanted frames; a new chunk
    starts when the next wanted frame is far enough away that seeking is
    cheaper than decoding through the gap (measured on a 1080p HEVC episode:
    one seek ~0.3 s, decoding ~27 s of video per second).
    """
    ordered = sorted(targets, key=lambda item: item[0])
    chunks, current = [], []
    for item in ordered:
        if current and (item[0] - current[-1][0] > max_gap or len(current) >= max_targets):
            chunks.append(current)
            current = []
        current.append(item)
    if current:
        chunks.append(current)
    return chunks


def output_size(src_width, src_height, frame_height=DEFAULT_FRAME_HEIGHT):
    """Even width and height at most frame_height tall; never upscales."""
    height = min(int(frame_height), int(src_height)) // 2 * 2
    width = int(round(src_width * height / src_height / 2)) * 2
    return max(2, width), max(2, height)


def chunk_command(ffmpeg, path, times, fps, start_time, size, threads=0, hardware=False):
    """One ffmpeg that seeks just before the first wanted frame, decodes
    forward (in software, or on the graphics card's video decoder with
    hardware=True), and outputs only the frames near the wanted times as raw
    RGB.

    hardware=True ("-hwaccel cuda" before the input, approved 2026-11-28 for
    Character Search stills only): the card decodes and each frame is copied
    back to system memory, so the frame picking, scaling and colour
    conversion below are the same processor steps as in software. Checked
    2026-11-28/29: every still byte-identical to software decoding on H.264
    (450 of 450), 10-bit HEVC (1221 of 1221) and AV1 (450 of 450). Speed:
    38 s against 57 s for one HEVC episode on a quiet PC (2026-11-18); not yet
    re-measured quietly for H.264 and AV1 (see the handoff). Scene Splitter's
    cutting, seeking and previews keep software decoding (AGENTS.md).

    Each wanted time t lets through every frame within one frame duration
    of it (so one or two frames). The reader then keeps the frame nearest
    to t. An earlier version let through only frames within HALF a frame
    of t: when t sat exactly between two frames (common, because 25/50/75
    percent of a clip whose ends are frame times often lands on a midpoint)
    and the container rounds timestamps to whole milliseconds, both
    neighbours fell just outside the window and the frame silently went
    missing (105 of 1131 on a real Kaguya episode).
    showinfo prints each picked frame's pts on stderr so the reader can
    tell which wanted time it belongs to.
    """
    step = 1.0 / fps
    windows = "+".join(
        f"between(t,{start_time + t - step:.6f},{start_time + t + step:.6f})" for t in sorted(set(times))
    )
    seek = max(0.0, start_time + min(times) - 1.0)
    # Stop reading just after the last wanted frame. Without this ffmpeg
    # decodes on to the end of the episode and holds back the tail of the
    # last frame until then (measured: 48 s for 6 frames).
    length = start_time + max(times) + 1.0 - seek
    width, height = size
    decoder = ["-hwaccel", "cuda"] if hardware else []
    return [
        ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info",
        "-threads", str(threads), *decoder,
        "-ss", f"{seek:.6f}", "-t", f"{length:.6f}", "-copyts", "-i", str(path),
        "-an", "-sn", "-dn",
        "-vf", f"select='{windows}',showinfo,scale={width}:{height}:flags=bicubic",
        "-fps_mode", "passthrough",
        "-pix_fmt", "rgb24", "-f", "rawvideo", "-",
    ]


def tie_to_this_process(process):
    """Windows: make ffmpeg die with this Python process however it ends,
    including a hard kill of the job by the app's Cancel. Reuses the job
    object that scene detection already uses. Best effort."""
    try:
        from clip_cli import _tie_to_this_process
    except Exception:
        return
    _tie_to_this_process(process)


STALL_SECONDS = 30.0


def read_chunk(command, times, fps, start_time, size, cancelled=lambda: False, on_start=None,
               stall_seconds=STALL_SECONDS):
    """Run one chunk command and yield (wanted_time, array_or_None, reason).

    Every distinct wanted time is yielded exactly once: with the decoded
    frame nearest to it (HxWx3 uint8 RGB; ties go to the earlier frame), or
    with None and a reason ("no-frame", "stalled", "cancelled"). Frames come
    out in time order, so a wanted time is settled as soon as a frame at or
    after it arrives. Stops ffmpeg on cancel, stall or early exit.
    """
    width, height = size
    frame_bytes = width * height * 3
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    tie_to_this_process(process)
    if on_start:
        on_start(process)
    pts_queue = queue.Queue()

    def drain():
        for raw in iter(process.stderr.readline, b""):
            line = raw.decode("utf-8", errors="replace")
            if "Parsed_showinfo" in line:
                match = _PTS.search(line)
                if match:
                    pts_queue.put(float(match.group(1)))
        pts_queue.put(None)

    threading.Thread(target=drain, name="charsearch-ffmpeg-stderr", daemon=True).start()
    pending = sorted(set(round(float(t), 6) for t in times))
    window = 1.0 / fps + 1e-4
    best = {}  # wanted time -> (distance, array)
    reason = "no-frame"
    try:
        while pending:
            if cancelled():
                reason = "cancelled"
                break
            data = process.stdout.read(frame_bytes)
            if len(data) < frame_bytes:
                if cancelled():
                    reason = "cancelled"
                break
            try:
                pts = pts_queue.get(timeout=stall_seconds)
            except queue.Empty:
                reason = "stalled"
                break
            if pts is None:
                break
            local = pts - start_time
            frame = None
            for t in pending:
                distance = abs(local - t)
                if distance <= window and (t not in best or distance < best[t][0] - 1e-9):
                    if frame is None:
                        frame = np.frombuffer(data, dtype=np.uint8).reshape(height, width, 3)
                    best[t] = (distance, frame)
            settled = [t for t in pending if t <= local + 1e-6]
            for t in settled:
                pending.remove(t)
                found = best.pop(t, None)
                yield (t, found[1], "") if found else (t, None, "no-frame")
        for t in pending:
            found = best.pop(t, None)
            if found and reason != "cancelled":
                yield t, found[1], ""
            else:
                yield t, None, reason
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()


def find_tool(name):
    """ffmpeg / ffprobe from ULTIMATE_AMV_TOOLS_DIR (set by the app), else the
    legacy tools folder next to the bundled Python. Never the system PATH."""
    import os
    import sys
    from pathlib import Path

    configured = os.environ.get("ULTIMATE_AMV_TOOLS_DIR")
    folder = Path(configured) if configured else Path(sys.executable).resolve().parent.parent / "tools"
    for candidate in (folder / f"{name}.exe", folder / name):
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError(f"{name} was not found in {folder}. Set ULTIMATE_AMV_TOOLS_DIR to the app's tools folder.")


def probe_video(path, ffprobe=None):
    """fps, stream start time, size and duration of the first video stream."""
    import json

    command = [
        ffprobe or find_tool("ffprobe"), "-v", "error", "-select_streams", "v:0",
        "-show_entries", "stream=codec_name,avg_frame_rate,r_frame_rate,start_time,width,height,duration:format=duration,start_time",
        "-of", "json", str(path),
    ]
    result = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"Could not read the video {path}: {result.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    data = json.loads(result.stdout.decode("utf-8", "replace") or "{}")
    streams = data.get("streams") or []
    if not streams:
        raise RuntimeError(f"No video stream in {path}.")
    stream, fmt = streams[0], data.get("format") or {}

    def rate(text):
        try:
            num, _, den = str(text).partition("/")
            value = float(num) / float(den or 1)
            return value if value > 0 else None
        except (ValueError, ZeroDivisionError):
            return None

    def number(*values):
        for value in values:
            try:
                return float(value)
            except (TypeError, ValueError):
                continue
        return 0.0

    return {
        "codec": str(stream.get("codec_name") or "").lower(),
        "fps": rate(stream.get("avg_frame_rate")) or rate(stream.get("r_frame_rate")) or 24000 / 1001,
        "start_time": number(stream.get("start_time"), fmt.get("start_time")),
        "width": int(stream.get("width") or 0),
        "height": int(stream.get("height") or 0),
        "duration": number(fmt.get("duration"), stream.get("duration")),
    }


DEFAULT_WORKERS = 4
UNAVAILABLE_REASON = {
    "no-frame": "no frame could be decoded at this time (past the end of the video or a damaged spot)",
    "stalled": "ffmpeg stopped producing frames for 30 s",
    "cancelled": "cancelled",
}


def read_frames(path, targets, info, size, workers=DEFAULT_WORKERS, cancelled=lambda: False,
                ffmpeg=None, processes=None, decoder=None, log=lambda message: None):
    """Read every wanted frame of one video, several chunks at once.

    targets: list of (time, tag). Yields (time, [tags], array_or_None,
    reason) once per distinct time, in completion order. A time the chunk
    pass misses gets one retry as a single seek; if that also fails it is
    yielded with None and a readable reason, never dropped.
    processes: optional set; live ffmpeg processes are kept in it so a
    cancel can kill them at once.
    decoder: optional dict {"hardware": bool}. With hardware True the chunks
    decode on the graphics card (chunk_command). A chunk that gets no frame
    at all that way is read again in software; when software does get
    frames, the card's decoder is taken to be unusable here and the rest of
    the run decodes in software ("hardware" becomes False, "fellBack" True,
    one log line). The single-seek retries always decode in software.
    """
    from concurrent.futures import ThreadPoolExecutor

    ffmpeg = ffmpeg or find_tool("ffmpeg")
    decoder = decoder if decoder is not None else {"hardware": False}
    decoder.setdefault("fellBack", False)
    fps, start_time = float(info["fps"]), float(info.get("start_time") or 0.0)
    tags = {}
    for time_value, tag in targets:
        tags.setdefault(round(float(time_value), 6), []).append(tag)
    chunks = plan_chunks([(t, None) for t in tags])
    # Bounded, so fast readers cannot pile up gigabytes of 720p frames while
    # the detector catches up.
    results = queue.Queue(maxsize=48)
    lock = threading.Lock()
    live = processes if processes is not None else set()

    def put(item):
        while True:
            try:
                results.put(item, timeout=0.5)
                return
            except queue.Full:
                if cancelled():
                    return

    def started(process):
        with lock:
            live.add(process)

    def read_once(times, hardware, hold_misses):
        """Read one chunk; frames are passed on at once. Returns the misses
        when hold_misses (not passed on yet), else passes them on too."""
        command = chunk_command(ffmpeg, path, times, fps, start_time, size, hardware=hardware)
        process_ref = []
        misses = []
        settled = set()  # times already passed on or held: each time is answered once
        try:
            for item in read_chunk(command, times, fps, start_time, size, cancelled,
                                   on_start=lambda p: (process_ref.append(p), started(p))):
                settled.add(item[0])
                if item[1] is None and hold_misses:
                    misses.append(item)
                else:
                    put(item)
        except Exception as error:  # noqa: BLE001 - reported per frame, never dropped
            misses += [(t, None, f"error: {error}") for t in sorted(set(round(float(t), 6) for t in times))
                       if t not in settled]
            if not hold_misses:
                for item in misses:
                    put(item)
                misses = []
        finally:
            with lock:
                for process in process_ref:
                    live.discard(process)
        return misses

    def run(times, software_only=False):
        if cancelled():
            for t in times:
                put((round(float(t), 6), None, "cancelled"))
            return
        hardware = decoder["hardware"] and not software_only
        if not hardware:
            read_once(times, False, hold_misses=False)
            return
        misses = read_once(times, True, hold_misses=True)
        got_none = len(misses) == len(set(round(float(t), 6) for t in times))
        if got_none and not cancelled() and not any(item[2] == "cancelled" for item in misses):
            # Not one frame from the card's decoder: read this chunk in software.
            again = read_once([item[0] for item in misses], False, hold_misses=True)
            if len(again) < len(misses):
                with lock:
                    if decoder["hardware"]:
                        decoder["hardware"], decoder["fellBack"] = False, True
                        log("The graphics card's video decoder could not read this episode; "
                            "the stills are decoded on the processor instead (same pictures).")
            misses = again
        for item in misses:
            put(item)

    def run_all(groups, software_only):
        with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
            futures = [pool.submit(run, [t for t, _ in group], software_only) for group in groups]
            for future in futures:
                future.result()
        put(None)

    def collect(groups, software_only=False):
        worker = threading.Thread(target=run_all, args=(groups, software_only), name="charsearch-frame-pool",
                                  daemon=True)
        worker.start()
        while True:
            try:
                item = results.get(timeout=0.5)
            except queue.Empty:
                if not worker.is_alive():
                    return
                continue
            if item is None:
                return
            yield item

    retry = []
    for t, array, reason in collect(chunks):
        if array is None and reason == "no-frame" and not cancelled():
            retry.append(t)
            continue
        yield t, tags[t], array, UNAVAILABLE_REASON.get(reason, reason) if array is None else ""
    if retry:
        for t, array, reason in collect([[(t, None)] for t in retry], software_only=True):
            yield t, tags[t], array, UNAVAILABLE_REASON.get(reason, reason) if array is None else ""
