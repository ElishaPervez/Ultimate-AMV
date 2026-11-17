"""Answer keys (hand-made "these clips contain character X") and scoring.

File shape (JSON), one file per character per episode:
{
  "kind": "ultimate-amv-character-answer-key",
  "version": 1,
  "character": "Kaguya",
  "episode": {"name": "ep09.mkv", "path": "C:\\\\...\\\\ep09.mkv", "fingerprint": "<sha256 hex>"},
  "clips": [{"start": 12.345, "end": 18.9, "id": "optional UI clip id"}],
  "reference": [{"start": 40.1, "end": 44.0}],   (optional, 1 to 3 clips)
  "createdAt": "2026-11-12T20:30:00Z"
}
Location: <state dir>\\character_search_answer_keys\\<fingerprint first 16>\\<slug>.json
(answer_key_path). Kept OUTSIDE the character_search cache folder so the
app's "Clear cache" can never delete hand-made keys.
"""

import re
from pathlib import Path

KIND = "ultimate-amv-character-answer-key"


def answer_key_path(fingerprint, character, state_dir=None):
    if state_dir is None:
        from amv_audio.config import STATE_DIR

        state_dir = STATE_DIR
    return Path(state_dir) / "character_search_answer_keys" / str(fingerprint)[:16] / f"{slug(character)}.json"


def slug(name):
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", str(name).strip()).strip("-.")
    return text.lower() or "character"


def overlap_fraction(a_start, a_end, b_start, b_end):
    """Shared time as a fraction of the shorter clip (0 when they do not touch)."""
    shared = min(a_end, b_end) - max(a_start, b_start)
    shorter = min(a_end - a_start, b_end - b_start)
    if shared <= 0 or shorter <= 0:
        return 0.0
    return shared / shorter


def expected_positive(clips, key_clips, min_fraction=0.5):
    """Indexes of current clips that the answer key says contain the character.

    Matching is by overlap, not equality, so a clip list from a slightly
    different scene detection run still lines up.
    """
    positives = set()
    for index, clip in enumerate(clips):
        for key_clip in key_clips:
            if overlap_fraction(clip["start"], clip["end"], key_clip["start"], key_clip["end"]) >= min_fraction:
                positives.add(index)
                break
    return positives


def counts_at(scores, positives, threshold, excluded=()):
    """scores: index -> score or None. Returns found / missed / wrongly
    included, plus notChecked: clips with no score (the matcher gave no
    answer, for example a failed request or a run stopped by a daily limit).
    Those are left out of found, missed and wrongly included alike, so a
    matcher that could not answer is neither punished with misses nor
    rewarded with clean rejections."""
    found = missed = wrong = not_checked = 0
    for index, score in scores.items():
        if index in excluded:
            continue
        if score is None:
            not_checked += 1
            continue
        included = score >= threshold
        if index in positives:
            if included:
                found += 1
            else:
                missed += 1
        elif included:
            wrong += 1
    precision = found / (found + wrong) if found + wrong else 0.0
    recall = found / (found + missed) if found + missed else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    return {
        "threshold": threshold,
        "found": found,
        "missed": missed,
        "wronglyIncluded": wrong,
        "notChecked": not_checked,
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
    }
