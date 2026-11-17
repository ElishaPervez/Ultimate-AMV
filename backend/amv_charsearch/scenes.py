"""Scene times for character search, computed the same way as Scene Splitter.

Scene detection reports each scene's raw start and end. Scene Splitter plays
and previews a scene a few frames INSIDE those times (previewClipRange in
src/lib/sceneRange.ts), because a raw start sits on the last frame of the
previous scene. Character search samples its stills inside that same padded
window, and saved scans are keyed by those times, so this must stay identical
to the TypeScript version: both are checked against the same cases in
backend/tests/fixtures/preview_ranges.json.

Export uses the raw times (sourceStart / sourceEnd); previews use the padded
ones (start / end).
"""

import math


def preview_range(start, end, fps, index):
    """(start, end) moved inward like Scene Splitter's previewClipRange."""
    start, end = float(start), float(end)
    duration = max(0.0, end - start)
    if duration <= 0.2:
        return start, end
    safe_fps = fps if isinstance(fps, (int, float)) and math.isfinite(fps) and fps > 0 else 24.0
    start_frame_pad = min(0.16, max(0.08, 3 / safe_fps))
    end_frame_pad = min(0.22, max(0.12, 5 / safe_fps))
    max_total_pad = max(0.0, duration - 0.2)
    start_pad = 0.0 if index == 0 or start <= 0 else min(start_frame_pad, max_total_pad / 2)
    end_pad = min(end_frame_pad, max_total_pad - start_pad)
    return start + start_pad, end - end_pad


def scene_windows(scenes, fps):
    """Scene detector scenes ([{index, start, end}]) -> one dict per scene with
    the raw source times and the padded preview times. Clamped exactly as the
    Scene Splitter grid does before padding (start >= 0, at least 0.2 s long).
    Times are rounded to the microsecond so every caller names the same clip."""
    windows = []
    for position, scene in enumerate(scenes):
        index = int(scene.get("index", position))
        source_start = max(0.0, float(scene["start"]))
        source_end = max(source_start + 0.2, float(scene["end"]))
        start, end = preview_range(source_start, source_end, fps, index)
        windows.append({
            "id": str(index),
            "index": index,
            "sourceStart": round(source_start, 6),
            "sourceEnd": round(source_end, 6),
            "start": round(start, 6),
            "end": round(end, 6),
        })
    return windows
