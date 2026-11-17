"""The "no face visible" check: flags, saving, resuming after a stop, and the
flags reaching scene lines only once an episode is fully checked.

A stand-in face finder (no model download): a red still has a clear face in
the middle, a blue still a doubtful one (under the cutoff), a green still none.
"""

import json
import sys
from pathlib import Path

import numpy as np
import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from amv_charsearch import cache, faces  # noqa: E402
from amv_charsearch.pipeline import ClipSpec, EpisodeStore  # noqa: E402

COLOURS = {"red": (255, 0, 0), "blue": (0, 0, 255), "green": (0, 160, 0)}
HEAD = [60, 30, 100, 90]   # a head box in the middle of a 160 x 120 still


class FakeFaces:
    """Reads the still's colour: red = face 0.9, blue = face 0.2, green = none.
    Each face sits in the middle of the still."""

    device = "cpu"
    providers = ["FakeProvider"]

    def __init__(self, stop_after=None):
        self.stills = 0
        self.stop_after = stop_after

    def prepare_input(self, image):
        return np.asarray(image, dtype=np.float32).reshape(-1, 3).mean(axis=0)

    def detect_prepared(self, inputs, sizes, confidence=None, iou=None):
        found = []
        for mean, (w, h) in zip(inputs, sizes):
            self.stills += 1
            r, g, b = mean
            face = [w // 2 - 10, h // 2 - 10, w // 2 + 10, h // 2 + 10]
            if r > 150:
                found.append([(face, "face", 0.9)])
            elif b > 150:
                found.append([(face, "face", 0.2)])
            else:
                found.append([])
        return found


def _store(root, scenes):
    """An episode's saved scan: per scene 3 stills of one colour, each with one head."""
    store = EpisodeStore(root, "fp", "sample", "detect")
    keys = []
    for number, colour in enumerate(scenes):
        spec = ClipSpec(str(number), number * 2.0, number * 2.0 + 2.0)
        still = np.zeros((120, 160, 3), dtype=np.uint8)
        still[:, :] = COLOURS[colour]
        store.save_frames(spec.key, spec, [(i, spec.start + i * 0.5, still, None) for i in range(3)])
        store.save_cutouts(spec.key, {"frames": [
            {"index": i, "cutouts": [{"box": HEAD, "cropBox": HEAD, "label": "head", "score": 0.9}]} for i in range(3)]})
        keys.append(spec.key)
    return store, keys


class Stop(Exception):
    pass


def test_a_head_has_a_face_when_a_confident_face_centre_is_inside_it():
    faces_found = [[70, 40, 90, 60, 0.31], [0, 0, 10, 10, 0.95]]
    assert faces.face_score(HEAD, faces_found) == pytest.approx(0.31)
    assert faces.has_face(faces.face_score(HEAD, faces_found))
    assert not faces.has_face(faces.face_score(HEAD, [[70, 40, 90, 60, 0.29]]))
    # A face whose box overlaps the head but whose centre is outside does not count.
    assert faces.face_score(HEAD, [[90, 40, 130, 60, 0.9]]) == 0.0
    assert faces.face_score(None, faces_found) == 0.0


def test_check_saves_every_scene_and_the_finished_marker(tmp_path):
    store, keys = _store(tmp_path, ["red", "blue", "green"])
    folder = faces.faces_dir(store.base, "sample")
    finder = FakeFaces()
    seen = []
    summary = faces.check_episode(store, folder, keys, finder, progress=lambda done, total: seen.append((done, total)))
    assert summary["stills"] == 9 and summary["checkedNow"] == 9 and finder.stills == 9
    assert summary["heads"] == 9 and summary["noFaceHeads"] == 6  # blue (doubtful) and green (none)
    assert seen[0] == (0, 9) and seen[-1] == (9, 9)
    saved = json.loads((folder / f"{keys[0]}.json").read_text(encoding="utf-8"))
    assert saved["clip"] == keys[0] and len(saved["frames"]) == 3
    assert saved["heads"][0] == {"frame": 0, "cutout": 0, "box": HEAD, "face": True, "faceScore": 0.9}
    assert faces.read_done(folder, keys)["stills"] == 9
    # Nothing is left behind under a temporary name.
    assert not list(folder.glob("*.part"))


def test_a_stopped_check_resumes_after_the_last_saved_scene(tmp_path, monkeypatch):
    monkeypatch.setattr(faces, "GROUP_STILLS", 3)  # one scene per step
    store, keys = _store(tmp_path, ["red", "blue", "green", "red"])
    folder = faces.faces_dir(store.base, "sample")
    finder = FakeFaces()
    steps = []

    def check():
        steps.append(1)
        if len(steps) == 3:  # stop before the third scene
            raise Stop()

    with pytest.raises(Stop):
        faces.check_episode(store, folder, keys, finder, check=check)
    assert faces.read_done(folder, keys) is None  # never trusted as finished
    assert [faces.read_clip(folder, key) is not None for key in keys] == [True, True, False, False]

    # A file cut short by a power cut is not trusted either: it is done again.
    (folder / f"{keys[1]}.json").write_text('{"version": 1, "clip": "', encoding="utf-8")
    again = FakeFaces()
    summary = faces.check_episode(store, folder, keys, again)
    assert again.stills == 9 and summary["checkedNow"] == 9  # scenes 2, 3 and 4 only
    assert faces.read_done(folder, keys) is not None
    assert summary["noFaceHeads"] == 6


def test_flags_reach_scene_heads_only_once_the_episode_is_done(tmp_path):
    store, keys = _store(tmp_path, ["red", "green"])
    folder = faces.faces_dir(store.base, "sample")
    heads = [{"frame": 0, "cutout": 0, "box": HEAD, "junk": []}]
    assert faces.EpisodeFaces(folder, keys).apply(keys[0], heads) is heads  # not checked yet
    faces.check_episode(store, folder, keys, FakeFaces())
    checked = faces.EpisodeFaces(folder, keys)
    assert checked.done
    assert checked.apply(keys[0], heads)[0]["face"] is True
    flagged = checked.apply(keys[1], heads)[0]
    assert flagged["face"] is False and flagged["faceScore"] == 0.0 and flagged["junk"] == []
    assert "face" not in heads[0]  # the saved line itself is never changed
    # A different scene list (the episode was split again) is not covered by the old marker.
    assert not faces.EpisodeFaces(folder, keys[:1]).done


def test_the_face_check_settings_name_their_own_folder():
    key = cache.settings_key("sample", faces.settings())
    assert faces.faces_dir("scan", "sample") == Path("scan") / f"faces-{key}"
    assert faces.faces_dir("scan", "other") != faces.faces_dir("scan", "sample")
