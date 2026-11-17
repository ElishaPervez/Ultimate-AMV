"""Every head the scan found in a scene, for the page: where it is, which
character card it is closest to, and whether it is "junk" that the "Only these
characters" switch should not count.

Junk rules come from the junk-filter experiment (report:
experiments/character-search/results/junk-filter-2026-11-15/report.txt). They
use only what the scan already saved (the head box, the head finder's
confidence and the still size), so nothing is rescanned. Junk heads still
match character cards exactly as before: the rules only decide which heads
count as "someone else is in the shot".
"""

SMALL = 0.06       # head shorter than 6% of the still's height (report suggested 8%; 6% hides fewer real classmates)
UNSURE = 0.70      # head finder less than 70% sure
CUT_OFF = 0.60     # box touches the frame edge and less than 60% of a normal head shape is in shot
EDGE_MARGIN = 2    # pixels: a box this close to the frame edge touches it
# Typical head box height / width, measured on boxes that touch no edge
# (1.067 on Kaguya S2E09, 1.017 on Trix S01E01).
HEAD_SHAPE = 1.04


def junk_reasons(box, width, height, confidence):
    """The junk rules this head fails, in a fixed order (empty = kept)."""
    reasons = []
    if not box or not width or not height:
        return reasons
    x0, y0, x1, y1 = box
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    if h / height < SMALL:
        reasons.append("small")
    if confidence is not None and confidence < UNSURE:
        reasons.append("unsure")
    sides = x0 <= EDGE_MARGIN or x1 >= width - EDGE_MARGIN
    ends = y0 <= EDGE_MARGIN or y1 >= height - EDGE_MARGIN
    visible = 1.0
    if sides:
        visible = min(visible, w / (h / HEAD_SHAPE))
    if ends:
        visible = min(visible, h / (w * HEAD_SHAPE))
    if (sides or ends) and visible < CUT_OFF:
        reasons.append("cutoff")
    return reasons


def head_entries(clip, rows, characters, scores):
    """One entry per head row: rows are [frame, cutout, ...] as the matcher
    keeps them, characters[i] the card the head is closest to (None for a
    one-character search: always card 0) and scores[i] its score for it."""
    frames = {frame.index: frame for frame in clip.frames}
    cutouts = {(c.frame_index, c.index): c for c in clip.cutouts}
    entries = []
    for number, row in enumerate(rows):
        frame_index, cutout_index = row[0], row[1]
        cutout = cutouts.get((frame_index, cutout_index))
        frame = frames.get(frame_index)
        if cutout is None:
            continue
        width = getattr(frame, "width", None) if frame else None
        height = getattr(frame, "height", None) if frame else None
        confidence = None if cutout.score is None else round(float(cutout.score), 4)
        entries.append({
            "frame": frame_index, "cutout": cutout_index,
            "box": [int(v) for v in cutout.box] if cutout.box else None,
            "cropBox": [int(v) for v in cutout.crop_box] if cutout.crop_box else None,
            "size": [width, height] if width and height else None,
            "confidence": confidence,
            "character": 0 if characters is None else int(characters[number]),
            "score": round(float(scores[number]), 6),
            "junk": junk_reasons(cutout.box, width, height, confidence),
        })
    return entries
