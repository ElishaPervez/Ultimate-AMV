"""Heads picked from a scan (head gallery, "Add to card") as search pictures,
and pictures with no character in them.

The bug (build log 2026-11-15): a picked head was saved as a plain picture,
so the search ran the head finder again on the tight cut-out. On the back of
Kaguya's head (104 x 132 pixels) it found nothing, and that one refused
picture stopped the whole search with "No character found in this image".

Here the app's own jobs run end to end on a small generated video: the scan,
the head gallery, then the search. CCIP runs on a fake feature model (a
picture's mean colour) and the head finder is a fake that, like the real one
on that back of a head, finds nothing in a picture narrower than 100 pixels
(every padded head cut-out here is 96 pixels wide).
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from amv_charsearch import frames, jobs  # noqa: E402
from amv_charsearch.matchers import ccip  # noqa: E402
from amv_charsearch.pipeline import NO_CHARACTER_MESSAGE, head_record_path  # noqa: E402

COLOURS = ["red", "blue", "red", "green"]


def _ffmpeg():
    try:
        return frames.find_tool("ffmpeg")
    except FileNotFoundError:
        found = shutil.which("ffmpeg")
        if not found:
            pytest.skip("ffmpeg is not available")
        return found


@pytest.fixture(scope="module")
def episode(tmp_path_factory):
    path = tmp_path_factory.mktemp("picked_heads") / "episode.mkv"
    inputs, labels = [], []
    for number, colour in enumerate(COLOURS):
        inputs += ["-f", "lavfi", "-i", f"color=c={colour}:s=160x120:r=24000/1001:d=2"]
        labels.append(f"[{number}:v]")
    command = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex",
               "".join(labels) + f"concat=n={len(COLOURS)}:v=1:a=0[v]", "-map", "[v]", "-c:v", "mpeg4", "-q:v", "2",
               str(path)]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=120)
    return path


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    import amv_audio.config as config

    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    monkeypatch.setenv("ULTIMATE_AMV_TOOLS_DIR", str(Path(_ffmpeg()).parent))
    monkeypatch.setattr(ccip.CcipMatcher, "model_specs", lambda self: [])


class TightCropBlindDetector:
    """A head in the middle of every still; nothing in a black picture or in
    one narrower than 100 pixels (a tight head cut-out)."""

    providers = ["FakeProvider"]
    seen = []

    def detect(self, image, confidence=None, iou=None):
        w, h = image.size
        TightCropBlindDetector.seen.append((w, h))
        if w < 100 or np.asarray(image.convert("RGB"), dtype=np.float32).mean() < 5:
            return []
        return [([w // 4, h // 4, 3 * w // 4, 3 * h // 4], "head", 0.9)]


@pytest.fixture
def features(monkeypatch):
    """The fake feature model; returns the list of picture counts per call."""
    calls = []

    def fake(self, images):
        calls.append(len(images))
        rows = []
        for image in images:
            mean = np.asarray(image, dtype=np.float32).reshape(-1, 3).mean(axis=0) / 255.0
            row = np.zeros(768, dtype=np.float32)
            row[:3] = mean - 0.3
            rows.append(row)
        return np.stack(rows) if rows else np.zeros((0, 768), dtype=np.float32)

    monkeypatch.setattr(ccip.CcipMatcher, "features", fake)
    return calls


def _base(root):
    return {"device": "cpu", "matcher": "ccip", "detector": "person", "cacheRoot": str(root)}


def _episode_item(path):
    return {"episodeId": "ep", "episode": str(path), "fps": 23.976,
            "scenes": [{"index": n, "start": n * 2.0, "end": n * 2.0 + 2.0} for n in range(len(COLOURS))]}


def _scan_and_gallery(path, root):
    """The app's scan of the episode, then its head gallery file."""
    lines = []
    code = jobs.run_scan({**_base(root), **_episode_item(path)}, lines.append,
                         detector_factory=TightCropBlindDetector)
    assert code == 0, lines[-1]
    lines = []
    code = jobs.run_gallery({**_base(root), **_episode_item(path)}, lines.append)
    assert code == 0, lines[-1]
    return json.loads(Path(lines[-1]["path"]).read_text(encoding="utf-8"))


def _pick(gallery, scene, folder, name, record=True):
    """What the page does with a picked head: its padded cut-out saved as a
    PNG, plus (since the fix) the head record next to it."""
    head = next(h for h in gallery["heads"] if h["scene"] == scene)
    still = gallery["stills"][head["still"]]
    picture = Path(folder) / f"{name}.png"
    with Image.open(still) as opened:
        opened.convert("RGB").crop(tuple(head["cropBox"])).save(picture)
    if record:
        head_record_path(picture).write_text(json.dumps(
            {"still": still, "frame": head["frame"], "cutout": head["cutout"], "cropBox": head["cropBox"]}),
            encoding="utf-8")
    return str(picture)


def _search(path, root, characters, search_id="s"):
    lines = []

    def emit(payload):
        json.dumps(payload)
        lines.append(payload)

    request = {**_base(root), "searchId": search_id, "episodes": [_episode_item(path)],
               "reference": {"characters": characters}}
    code = jobs.run_search_many(request, emit, None, detector_factory=TightCropBlindDetector)
    clips = {line["sceneIndex"]: line for line in lines if line["type"] == "clip"}
    return code, lines, clips


def _black(folder, name="black.png"):
    path = Path(folder) / name
    Image.new("RGB", (200, 200), (0, 0, 0)).save(path)
    return str(path)


def test_a_picked_head_is_searched_with_its_saved_fingerprint(episode, tmp_path, features):
    root = tmp_path / "cache"
    gallery = _scan_and_gallery(episode, root)
    head = _pick(gallery, 0, tmp_path, "head-red")
    assert Image.open(head).size[0] < 100  # a tight cut-out the head finder misses

    # Before the fix the picture alone went through the head finder: refused.
    plain = _pick(gallery, 0, tmp_path, "pasted-red", record=False)
    code, lines, clips = _search(episode, root, [{"id": "k", "role": "include", "images": [plain]}])
    assert code == 1 and not clips
    assert lines[-1]["type"] == "search-error" and lines[-1]["message"] == NO_CHARACTER_MESSAGE

    # With its head record: no head finder, no feature model, the scan's own numbers.
    TightCropBlindDetector.seen.clear()
    features.clear()
    code, lines, clips = _search(episode, root, [{"id": "k", "role": "include", "images": [head]}])
    assert code == 0, lines[-1]
    assert TightCropBlindDetector.seen == [] and features == []
    assert not [line for line in lines if line["type"] in ("search-error", "reference-note")]
    assert clips[0]["score"] == pytest.approx(1.0) and clips[2]["score"] == pytest.approx(1.0)  # red scenes
    assert clips[1]["score"] < 0.5 and clips[3]["score"] < 0.5  # blue, green
    assert clips[0]["characters"][0]["score"] == clips[0]["score"]

    # After a restart (a new job) the same picture replays the saved scores.
    code, lines, again = _search(episode, root, [{"id": "k", "role": "include", "images": [head]}])
    assert all(line["cached"] for line in again.values())
    assert {n: line["score"] for n, line in again.items()} == {n: line["score"] for n, line in clips.items()}


def test_picked_heads_work_with_several_cards_exclude_and_only(episode, tmp_path, features):
    root = tmp_path / "cache"
    gallery = _scan_and_gallery(episode, root)
    red, blue = _pick(gallery, 0, tmp_path, "head-red"), _pick(gallery, 1, tmp_path, "head-blue")
    code, lines, clips = _search(episode, root, [{"id": "k", "role": "include", "images": [red]},
                                                 {"id": "m", "role": "exclude", "images": [blue]}])
    assert code == 0, lines[-1]
    assert [round(c["score"], 3) for c in clips[0]["characters"]] == [1.0, 0.0]
    assert [round(c["score"], 3) for c in clips[1]["characters"]] == [0.0, 1.0]
    # Each scene line lists its heads with the closest card, for "Only these characters".
    assert clips[1]["detail"]["heads"] and all(h["character"] == 1 for h in clips[1]["detail"]["heads"])


def test_a_picked_head_whose_scan_changed_is_described_as_one_head(episode, tmp_path, features):
    root = tmp_path / "cache"
    gallery = _scan_and_gallery(episode, root)
    head = _pick(gallery, 0, tmp_path, "head-red")
    record = json.loads(head_record_path(head).read_text(encoding="utf-8"))
    record["cropBox"] = [0, 0, 1, 1]  # no longer the head the scan saved
    head_record_path(head).write_text(json.dumps(record), encoding="utf-8")
    TightCropBlindDetector.seen.clear()
    features.clear()
    code, lines, clips = _search(episode, root, [{"id": "k", "role": "include", "images": [head]}])
    assert code == 0, lines[-1]
    assert TightCropBlindDetector.seen == [] and features == [1]  # the picture itself, once, as one head
    assert clips[0]["score"] > 0.95 and clips[1]["score"] < 0.5


def test_a_picture_with_no_character_is_left_out_and_named(episode, tmp_path, features):
    root = tmp_path / "cache"
    gallery = _scan_and_gallery(episode, root)
    red = _pick(gallery, 0, tmp_path, "head-red")
    black = _black(tmp_path)
    code, lines, clips = _search(episode, root, [{"id": "k", "role": "include", "images": [black, red]}])
    assert code == 0, lines[-1]
    note = next(line for line in lines if line["type"] == "reference-note")
    assert note["refused"] == [{"character": 0, "characterId": "k", "picture": 0, "path": black}]
    assert note["skipped"] == []
    assert clips[0]["score"] == pytest.approx(1.0)
    # The left-out picture is not part of the saved scores' name: same as the red head alone.
    code, lines, alone = _search(episode, root, [{"id": "k", "role": "include", "images": [red]}])
    assert all(line["cached"] for line in alone.values())


def test_an_exclude_card_with_no_usable_picture_is_skipped(episode, tmp_path, features):
    root = tmp_path / "cache"
    gallery = _scan_and_gallery(episode, root)
    red = _pick(gallery, 0, tmp_path, "head-red")
    black = _black(tmp_path)
    code, lines, clips = _search(episode, root, [{"id": "k", "role": "include", "images": [red]},
                                                 {"id": "x", "role": "exclude", "images": [black]}])
    assert code == 0, lines[-1]
    note = next(line for line in lines if line["type"] == "reference-note")
    assert note["skipped"] == [{"character": 1, "characterId": "x"}]
    assert note["refused"][0]["path"] == black
    # Card order is kept; the skipped card scores 0 everywhere, so it hides nothing.
    assert [len(line["characters"]) for line in clips.values()] == [2, 2, 2, 2]
    assert all(line["characters"][1]["score"] == 0.0 for line in clips.values())
    assert clips[0]["characters"][0]["score"] == pytest.approx(1.0)


def test_an_include_card_with_no_usable_picture_blocks_the_search(episode, tmp_path, features):
    root = tmp_path / "cache"
    gallery = _scan_and_gallery(episode, root)
    red = _pick(gallery, 0, tmp_path, "head-red")
    black, black2 = _black(tmp_path), _black(tmp_path, "black2.png")
    code, lines, clips = _search(episode, root, [{"id": "k", "role": "include", "images": [red]},
                                                 {"id": "m", "role": "include", "images": [black, black2]}])
    assert code == 1 and not clips
    error = lines[-1]
    assert error["type"] == "search-error" and error["code"] == "no-character-in-reference"
    assert error["blocked"] == [1]
    assert [item["picture"] for item in error["refused"]] == [0, 1]
    assert "card 2" in error["message"]


def test_a_live_scan_takes_picked_heads_and_skips_bad_pictures(episode, tmp_path, features):
    """The scan job scores each new scene against the open search: same rules."""
    import queue

    root = tmp_path / "cache"
    gallery = _scan_and_gallery(episode, root)
    red = _pick(gallery, 0, tmp_path, "head-red")
    black = _black(tmp_path)
    commands = queue.Queue()
    commands.put({"type": "set-search", "searchId": "live",
                  "characters": [{"id": "k", "role": "include", "images": [black, red]}]})
    lines = []
    request = {**_base(tmp_path / "cache-2"), **_episode_item(episode)}  # a fresh scan, the head from the first
    code = jobs.run_scan(request, lines.append, None, commands, detector_factory=TightCropBlindDetector)
    assert code == 0, lines[-1]
    assert [line["type"] for line in lines if line["type"] in ("reference-note", "search-error")] == ["reference-note"]
    clips = {line["sceneIndex"]: line for line in lines if line["type"] == "clip"}
    assert clips[0]["score"] > 0.95 and clips[1]["score"] < 0.5
