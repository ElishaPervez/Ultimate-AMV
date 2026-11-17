"""Stills that could not be read are tried again on later runs (up to three
reads in all) instead of being saved as missing forever, and a read that was
stopped (Pause, cancel) is never saved as an answer.

Real ffmpeg on small generated videos with the fake detector of
test_charsearch_jobs; the still reader is wrapped to fail on purpose.
"""

import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for folder in (BACKEND, TESTS):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

from test_charsearch_jobs import (  # noqa: E402,F401 - fixtures are used by name
    FakeDetector, _episode, _picture, _scan, _search, episodes, isolated_state,
)

from amv_charsearch import frames as frames_mod, pipeline  # noqa: E402

REAL_READ = frames_mod.read_frames


MIDDLE_OF_SCENE_1 = (2.8, 3.1)  # scene 1 is 2 to 4 s; its padded stills sit near 2.54, 2.96 and 3.37 s


def failing_reader(window=MIDDLE_OF_SCENE_1, reason="no-frame"):
    """read_frames that reports the stills inside window (seconds) as unreadable."""
    calls = {"reads": 0}

    def read(path, targets, *args, **kwargs):
        calls["reads"] += 1
        for time_value, tags, array, why in REAL_READ(path, targets, *args, **kwargs):
            if window[0] < time_value < window[1]:
                yield time_value, tags, None, frames_mod.UNAVAILABLE_REASON.get(reason, reason)
            else:
                yield time_value, tags, array, why

    return read, calls


def records(root):
    base = next(p for p in Path(root).iterdir() if p.is_dir() and p.name != "references")
    folder = next(base.glob("frames-*"))
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in folder.glob("*.json")}


def missing(record):
    return [item["index"] for item in record["frames"] if item.get("unavailable")]


def test_a_still_that_failed_is_read_again_and_its_scene_is_redone(episodes, tmp_path, monkeypatch):
    root = tmp_path / "cache"
    # Scene 1 (2.0 to 4.0 s) has stills near 2.6, 3.0 and 3.4 s: the middle one fails.
    read, _ = failing_reader()
    monkeypatch.setattr(pipeline.frames_mod, "read_frames", read)
    code, lines = _scan(episodes["a"], root)
    assert code == 0, lines[-1]
    broken = [r for r in records(root).values() if missing(r)]
    assert len(broken) == 1 and missing(broken[0]) == [1] and broken[0]["readAttempts"] == 1

    # A search right away shows the scene with its missing still.
    red = _picture(tmp_path, "red.png", (255, 0, 0))
    code, lines = _search([_episode("ep-a", episodes["a"], 4)], root, [red])
    assert code == 0, lines[-1]

    # The reader works again: the next search reads that scene's stills again,
    # finds its heads again, and replays the other three scenes.
    monkeypatch.setattr(pipeline.frames_mod, "read_frames", REAL_READ)
    FakeDetector.calls = 0
    code, lines = _search([_episode("ep-a", episodes["a"], 4)], root, [red], search_id="s2")
    assert code == 0, lines[-1]
    assert not [r for r in records(root).values() if missing(r)]
    clips = {line["clipId"]: line for line in lines if line["type"] == "clip"}
    assert clips["1"]["cached"] is False and clips["1"]["unavailableFrames"] == []
    assert sum(1 for line in clips.values() if line["cached"]) == 3
    assert FakeDetector.calls == 3  # only the redone scene's three stills
    assert lines[-1]["counts"]["framesRead"] == 3


def test_a_still_that_keeps_failing_is_accepted_as_missing_after_three_reads(episodes, tmp_path, monkeypatch):
    root = tmp_path / "cache"
    read, calls = failing_reader()
    monkeypatch.setattr(pipeline.frames_mod, "read_frames", read)
    for run in range(1, 4):
        code, lines = _scan(episodes["a"], root)
        assert code == 0, lines[-1]
        broken = [r for r in records(root).values() if missing(r)]
        assert broken[0]["readAttempts"] == run
    assert calls["reads"] == 3
    # A fourth run reads nothing: three reads were enough to call it a damaged spot.
    code, lines = _scan(episodes["a"], root)
    assert code == 0 and calls["reads"] == 3 and lines[-1]["counts"]["framesRead"] == 0


def test_a_stopped_read_is_never_saved_as_a_missing_still(episodes, tmp_path, monkeypatch):
    root = tmp_path / "cache"
    read, _ = failing_reader(reason="cancelled")
    monkeypatch.setattr(pipeline.frames_mod, "read_frames", read)
    code, lines = _scan(episodes["a"], root)
    assert code == 0, lines[-1]
    saved = records(root)
    assert len(saved) == 3 and not [r for r in saved.values() if missing(r)]
    # An old record that has one saved anyway is read again.
    assert pipeline.needs_reading_again({"frames": [{"index": 0, "time": 1.0, "unavailable": "cancelled"}],
                                         "readAttempts": 9})
    assert pipeline.needs_reading_again({"frames": [{"index": 0, "time": 1.0, "unavailable": "stalled"}]})
    assert not pipeline.needs_reading_again({"frames": [{"index": 0, "time": 1.0, "unavailable": "x"}],
                                             "readAttempts": 3})
    monkeypatch.setattr(pipeline.frames_mod, "read_frames", REAL_READ)
    code, lines = _scan(episodes["a"], root)
    assert code == 0 and len(records(root)) == 4
