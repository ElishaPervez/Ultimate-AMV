from amv_charsearch.heads import head_entries, junk_reasons
from amv_charsearch.matchers.base import ClipView, CutoutView, FrameView


def test_junk_rules_follow_the_experiment_cutoffs():
    # A clear head in the middle of a 1280x720 still: kept.
    assert junk_reasons([500, 200, 650, 360], 1280, 720, 0.9) == []
    # Shorter than 6% of the still's height (43 px of 720).
    assert junk_reasons([500, 200, 540, 240], 1280, 720, 0.9) == ["small"]
    # Head finder less than 70% sure.
    assert junk_reasons([500, 200, 650, 360], 1280, 720, 0.69) == ["unsure"]
    # Cut by the left edge with only a sliver in shot.
    assert junk_reasons([0, 200, 60, 360], 1280, 720, 0.9) == ["cutoff"]
    # Touching the edge but mostly in shot is fine.
    assert junk_reasons([0, 200, 150, 360], 1280, 720, 0.9) == []


def test_head_entries_list_every_head_with_its_card_and_reasons():
    frames = [FrameView(0, 1.0, 1280, 720)]
    cutouts = [CutoutView(0, 0, "head", 0.95, [500, 200, 650, 360], [480, 180, 670, 380]),
               CutoutView(0, 1, "head", 0.5, [10, 10, 40, 40], [0, 0, 50, 50])]
    clip = ClipView("c", "x", 0.0, 1.0, frames, cutouts)
    entries = head_entries(clip, [[0, 0, 1.0], [0, 1, 1.0]], [1, 0], [0.8, 0.1])
    assert [e["character"] for e in entries] == [1, 0]
    assert entries[0]["junk"] == [] and entries[0]["size"] == [1280, 720]
    assert entries[1]["junk"] == ["small", "unsure"]
    assert entries[0]["cropBox"] == [480, 180, 670, 380]
