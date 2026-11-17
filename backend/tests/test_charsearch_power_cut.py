"""Power-cut safety of Character Search's saved scans.

A power cut (or a hard kill) can leave any saved file empty, cut short or
full of zero bytes, even after the rename that was meant to make it whole.
Every kind of file is damaged here in each of those three ways, and the next
job must notice, do that piece of work again and finish normally: never a
permanent failure such as numpy's "No data left in file", never a damaged
file trusted as if it were whole.

Real ffmpeg on small generated videos, the fake detector and colour stand-in
matcher of test_charsearch_jobs (no model, no GPU).
"""

import json
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for folder in (BACKEND, TESTS):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import test_charsearch_gallery as gallery_tests  # noqa: E402
from test_charsearch_jobs import (  # noqa: E402,F401 - fixtures are used by name
    FakeDetector, FakeFaceFinder, _episode, _picture, _scan, _scenes, _search, episodes, isolated_state,
)

from amv_charsearch import cache, gallery, jobs  # noqa: E402
from amv_charsearch.pipeline import ScoreLog, load_numbers  # noqa: E402

DAMAGE = ["empty", "cut-short", "zeroed"]


def damage(path, how):
    """What a power cut leaves behind."""
    data = Path(path).read_bytes()
    if how == "empty":
        Path(path).write_bytes(b"")
    elif how == "cut-short":
        Path(path).write_bytes(data[: max(1, len(data) // 2)])
    else:
        Path(path).write_bytes(b"\x00" * len(data))


def one(folder, pattern):
    found = sorted(Path(folder).glob(pattern))
    assert found, f"nothing matches {pattern} in {folder}"
    return found[0]


def scan_folder(root):
    folders = [p for p in Path(root).iterdir() if p.is_dir() and p.name != "references"]
    assert len(folders) == 1
    return folders[0]


def first_scan(path, root):
    code, lines = _scan(path, root)
    assert code == 0, lines[-1]
    return scan_folder(root)


@pytest.mark.parametrize("how", DAMAGE)
def test_a_damaged_stills_record_or_still_is_read_again(episodes, tmp_path, how):
    root = tmp_path / "cache"
    base = first_scan(episodes["a"], root)
    frames_dir = one(base, "frames-*")
    record = one(frames_dir, "*.json")
    still = one(frames_dir, "*.jpg")
    damage(record, how)
    damage(still, how)
    code, lines = _scan(episodes["a"], root)
    assert code == 0, lines[-1]
    done = lines[-1]
    assert done["type"] == "done" and done["scanned"] == 4
    assert done["counts"]["framesRead"] >= 3  # the damaged scenes' stills were read again
    assert cache.is_complete_jpeg(still)
    assert json.loads(record.read_text(encoding="utf-8"))["frames"]


@pytest.mark.parametrize("how", DAMAGE)
def test_a_damaged_heads_record_is_found_again(episodes, tmp_path, how):
    root = tmp_path / "cache"
    base = first_scan(episodes["a"], root)
    record = one(one(base, "cutouts-*"), "*.json")
    damage(record, how)
    FakeDetector.calls = 0
    code, lines = _scan(episodes["a"], root)
    assert code == 0, lines[-1]
    assert FakeDetector.calls == 3  # one scene's three stills, nothing else
    assert lines[-1]["counts"]["numbersComputed"] == 1  # and only that scene is described again
    assert json.loads(record.read_text(encoding="utf-8"))["frames"]


@pytest.mark.parametrize("how", DAMAGE)
def test_a_damaged_numbers_file_is_described_again(episodes, tmp_path, how):
    """The "No data left in file" failure: an empty numbers file used to stop
    the scan and every search over that episode, for good."""
    root = tmp_path / "cache"
    base = first_scan(episodes["a"], root)
    numbers = one(one(base, "numbers-*"), "*.npz")
    damage(numbers, how)
    assert load_numbers(numbers) is None
    code, lines = _scan(episodes["a"], root)
    assert code == 0, lines[-1]
    assert lines[-1]["counts"]["numbersComputed"] == 1
    assert load_numbers(numbers) is not None
    # A search over the episode works too (damage it again first).
    damage(numbers, how)
    red = _picture(tmp_path, "red.png", (255, 0, 0))
    code, lines = _search([_episode("ep-a", episodes["a"], 4)], root, [red])
    assert code == 0, lines[-1]
    assert len([line for line in lines if line["type"] == "clip"]) == 4


@pytest.mark.parametrize("how", DAMAGE)
def test_a_damaged_scores_file_replays_the_good_lines_and_scores_the_rest_again(episodes, tmp_path, how):
    root = tmp_path / "cache"
    first_scan(episodes["a"], root)
    red = _picture(tmp_path, "red.png", (255, 0, 0))
    code, lines = _search([_episode("ep-a", episodes["a"], 4)], root, [red])
    assert code == 0, lines[-1]
    scores = one(scan_folder(root), "scores-*/*.jsonl")
    rows = scores.read_bytes().splitlines(keepends=True)
    assert len(rows) == 4
    # The last line is hit (cut in half, or zeroed); the first three stay whole.
    last = rows[-1]
    if how == "empty":
        scores.write_bytes(b"")
    elif how == "cut-short":
        scores.write_bytes(b"".join(rows[:-1]) + last[: len(last) // 2])
    else:
        scores.write_bytes(b"".join(rows[:-1]) + b"\x00" * len(last))
    code, again = _search([_episode("ep-a", episodes["a"], 4)], root, [red], search_id="s2")
    assert code == 0, again[-1]
    clips = [line for line in again if line["type"] == "clip"]
    assert len(clips) == 4
    expected_cached = 0 if how == "empty" else 3
    assert sum(1 for line in clips if line["cached"]) == expected_cached
    # The new line went on a line of its own: all four replay next time.
    assert len(ScoreLog(scores).saved) == 4
    code, third = _search([_episode("ep-a", episodes["a"], 4)], root, [red], search_id="s3")
    assert all(line["cached"] for line in third if line["type"] == "clip")


@pytest.mark.parametrize("how", DAMAGE)
def test_a_damaged_reference_picture_record_is_made_again(episodes, tmp_path, how):
    root = tmp_path / "cache"
    first_scan(episodes["a"], root)
    red = _picture(tmp_path, "red.png", (255, 0, 0))
    assert _search([_episode("ep-a", episodes["a"], 4)], root, [red])[0] == 0
    saved = one(root / "references", "*.npz")
    damage(saved, how)
    FakeDetector.calls = 0
    code, lines = _search([_episode("ep-a", episodes["a"], 4)], root, [red], search_id="s2")
    assert code == 0, lines[-1]
    assert FakeDetector.calls == 1  # the picture's head was found again
    assert load_numbers(saved) is not None


@pytest.mark.parametrize("how", DAMAGE)
@pytest.mark.parametrize("which", ["scene", "done"])
def test_a_damaged_face_check_file_is_checked_again(episodes, tmp_path, how, which):
    root = tmp_path / "cache"
    first_scan(episodes["a"], root)
    request = {"episodeId": "ep-a", "episode": str(episodes["a"]), "scenes": _scenes(4), "fps": 23.976,
               "device": "cpu", "cacheRoot": str(root)}
    lines = []
    assert jobs.run_faces(request, lines.append, None, detector_factory=FakeFaceFinder) == 0, lines[-1]
    folder = one(scan_folder(root), "faces-*")
    target = folder / "done.json" if which == "done" else one(folder, "[!d]*.json")
    damage(target, how)
    lines = []
    assert jobs.run_faces(request, lines.append, None, detector_factory=FakeFaceFinder) == 0, lines[-1]
    done = lines[-1]
    assert done["type"] == "done" and not done.get("alreadyDone")
    assert done["checkedNow"] == (3 if which == "scene" else 0)
    assert done["heads"] == 9 and done["noFaceHeads"] == 3  # same answer as before the damage
    assert json.loads(target.read_text(encoding="utf-8"))["version"] == 1


@pytest.mark.parametrize("how", DAMAGE)
def test_a_damaged_head_gallery_file_is_built_again(tmp_path, how):
    request = gallery_tests._scan(tmp_path, [0, 1, 0, 1])
    first, payload = gallery_tests._run(request)
    damage(first["path"], how)
    again, rebuilt = gallery_tests._run(request)
    assert again["cached"] is False and again["path"] == first["path"]
    assert len(rebuilt["heads"]) == len(payload["heads"])
    third, _ = gallery_tests._run(request)
    assert third["cached"] is True
    assert gallery.read_saved(first["path"], [None], False) is None  # a list for other scenes is not reused


def test_half_written_files_left_by_a_pause_or_cut_are_cleaned_up_by_the_next_job(episodes, tmp_path):
    import os
    import time

    root = tmp_path / "cache"
    base = first_scan(episodes["a"], root)
    frames_dir = one(base, "frames-*")
    old = [frames_dir / "abc_1.jpg.4242.part", one(base, "numbers-*") / "abc.npz.4242.part"]
    fresh = frames_dir / "abc_2.jpg.4243.part"  # a write that may still be going on
    for path in [*old, fresh]:
        path.write_bytes(b"half")
    an_hour_ago = time.time() - 3600
    for path in old:
        os.utime(path, (an_hour_ago, an_hour_ago))
    code, lines = _scan(episodes["a"], root)
    assert code == 0, lines[-1]
    assert not any(path.exists() for path in old) and fresh.exists()
    assert any("Removed 2 half-written files" in line.get("message", "") for line in lines if line["type"] == "log")


def test_a_still_with_its_end_missing_is_not_a_complete_picture(tmp_path):
    from PIL import Image

    path = tmp_path / "still.jpg"
    Image.new("RGB", (32, 24), (200, 10, 10)).save(path, format="JPEG", quality=90)
    assert cache.is_complete_jpeg(path)
    data = path.read_bytes()
    path.write_bytes(data[:-10])
    assert not cache.is_complete_jpeg(path)
    path.write_bytes(b"\x00" * len(data))
    assert not cache.is_complete_jpeg(path)
    assert not cache.is_complete_jpeg(tmp_path / "missing.jpg")
