"""Character search scene times: the same padding as Scene Splitter."""

import json
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from amv_charsearch.scenes import preview_range, scene_windows  # noqa: E402

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "preview_ranges.json"


def test_padding_matches_the_shared_cases_used_by_the_scene_splitter_tests():
    cases = json.loads(FIXTURE.read_text(encoding="utf-8"))["cases"]
    assert len(cases) >= 8
    for case in cases:
        start, end = preview_range(case["start"], case["end"], case["fps"], case["index"])
        assert start == pytest.approx(case["expected"][0], abs=1e-6), case
        assert end == pytest.approx(case["expected"][1], abs=1e-6), case


def test_scene_windows_keep_raw_times_and_pad_the_preview_times():
    scenes = [{"index": 0, "start": 0.0, "end": 3.0}, {"index": 1, "start": 3.0, "end": 8.0},
              {"index": 2, "start": -0.5, "end": -0.4}]
    windows = scene_windows(scenes, 24.0)
    assert [w["id"] for w in windows] == ["0", "1", "2"]
    first, second, odd = windows
    assert (first["sourceStart"], first["sourceEnd"]) == (0.0, 3.0)
    assert first["start"] == 0.0 and first["end"] == pytest.approx(2.791667, abs=1e-6)
    assert (second["sourceStart"], second["sourceEnd"]) == (3.0, 8.0)
    assert second["start"] == pytest.approx(3.125) and second["end"] == pytest.approx(7.791667, abs=1e-6)
    # Clamped like the Scene Splitter grid: never before 0, at least 0.2 s long.
    assert odd["sourceStart"] == 0.0 and odd["sourceEnd"] == pytest.approx(0.2)


def test_scene_windows_are_stable_so_a_scan_and_a_later_search_name_the_same_clips():
    scenes = [{"index": n, "start": n * 2.002, "end": n * 2.002 + 2.002} for n in range(5)]
    assert scene_windows(scenes, 23.976) == scene_windows(json.loads(json.dumps(scenes)), 23.976)
