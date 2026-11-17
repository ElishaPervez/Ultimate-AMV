"""Character Search page jobs: the background scan and the many-episode search.

Real ffmpeg on small generated videos, a fake detector and the colour
stand-in matcher (no model downloads, no GPU). The fake detector finds "a
character" in every still except green ones, so the green scene plays the
part of a scene with nobody in it.
"""

import json
import queue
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

from amv_charsearch import frames  # noqa: E402
from amv_charsearch.jobs import run_scan, run_search_many  # noqa: E402
from amv_charsearch.pipeline import NO_CHARACTER_MESSAGE, CancelToken  # noqa: E402


def _ffmpeg():
    try:
        return frames.find_tool("ffmpeg")
    except FileNotFoundError:
        found = shutil.which("ffmpeg")
        if not found:
            pytest.skip("ffmpeg is not available")
        return found


def _make_video(path, colours, seconds=2):
    inputs, labels = [], []
    for number, colour in enumerate(colours):
        inputs += ["-f", "lavfi", "-i", f"color=c={colour}:s=160x120:r=24000/1001:d={seconds}"]
        labels.append(f"[{number}:v]")
    graph = "".join(labels) + f"concat=n={len(colours)}:v=1:a=0[v]"
    command = [_ffmpeg(), "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex", graph,
               "-map", "[v]", "-c:v", "mpeg4", "-q:v", "2", "-g", "12", str(path)]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=120)
    return path


@pytest.fixture(scope="module")
def episodes(tmp_path_factory):
    folder = tmp_path_factory.mktemp("charsearch_jobs")
    return {
        "a": _make_video(folder / "a.mkv", ["red", "blue", "red", "green"]),
        "b": _make_video(folder / "b.mkv", ["blue", "red"]),
    }


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    import amv_audio.config as config

    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    monkeypatch.setenv("ULTIMATE_AMV_TOOLS_DIR", str(Path(_ffmpeg()).parent))


def _is_green(image):
    r, g, b = np.asarray(image.convert("RGB"), dtype=np.float32).reshape(-1, 3).mean(axis=0)
    return g > 100 and g > r + 50 and g > b + 50


class FakeDetector:
    """Finds one character in every still except green video stills (a 64 x 64
    green reference picture still has one) and black pictures."""

    providers = ["FakeProvider"]
    calls = 0

    def detect(self, image, confidence=None, iou=None):
        FakeDetector.calls += 1
        w, h = image.size
        mean = np.asarray(image.convert("RGB"), dtype=np.float32).mean()
        if mean < 5 or (_is_green(image) and (w, h) != (64, 64)):
            return []
        return [([w // 4, h // 4, 3 * w // 4, 3 * h // 4], "head", 0.9)]


def _scenes(count):
    return [{"index": n, "start": n * 2.0, "end": n * 2.0 + 2.0} for n in range(count)]


def _picture(folder, name, colour):
    path = Path(folder) / name
    Image.new("RGB", (64, 64), colour).save(path)
    return str(path)


def _collect():
    lines = []

    def emit(payload):
        json.dumps(payload)  # every line must be JSON
        lines.append(payload)

    return lines, emit


def _scan(path, root, episode_id="ep-a", count=4, commands=None, cancel=None, search=None, emit=None):
    lines, collect = _collect()
    request = {"episodeId": episode_id, "episode": str(path), "scenes": _scenes(count), "fps": 23.976,
               "device": "cpu", "matcher": "colour-standin", "cacheRoot": str(root)}
    if search:
        request["search"] = search
    code = run_scan(request, emit or collect, cancel, commands, detector_factory=FakeDetector)
    return code, lines


def _search(episodes, root, images, search_id="s1"):
    lines, emit = _collect()
    request = {"searchId": search_id, "episodes": episodes, "reference": {"images": images}, "device": "cpu",
               "matcher": "colour-standin", "cacheRoot": str(root)}
    code = run_search_many(request, emit, None, detector_factory=FakeDetector)
    return code, lines


def _episode(episode_id, path, count):
    return {"episodeId": episode_id, "episode": str(path), "scenes": _scenes(count), "fps": 23.976}


def test_scan_then_search_replays_saved_work_and_reports_scene_times(episodes, tmp_path):
    root = tmp_path / "cache"
    code, lines = _scan(episodes["a"], root)
    assert code == 0, lines[-1]
    done = lines[-1]
    assert done["type"] == "done" and done["scanned"] == 4 and done["episodeId"] == "ep-a"
    assert [line for line in lines if line["type"] == "progress"][-1]["percent"] == 100.0
    assert not [line for line in lines if line["type"] == "clip"]  # no search active: nothing scored

    FakeDetector.calls = 0
    red = _picture(tmp_path, "red.png", (255, 0, 0))
    code, lines = _search([_episode("ep-a", episodes["a"], 4)], root, [red])
    assert code == 0, lines[-1]
    assert FakeDetector.calls == 1  # only the reference picture; every scene came from the scan
    clips = {line["clipId"]: line for line in lines if line["type"] == "clip"}
    assert set(clips) == {"0", "1", "2", "3"}
    assert clips["0"]["score"] > clips["1"]["score"] and clips["2"]["score"] > clips["1"]["score"]
    second = clips["1"]
    assert second["episodeId"] == "ep-a" and second["sceneIndex"] == 1
    assert (second["sourceStart"], second["sourceEnd"]) == (2.0, 4.0)  # raw, for export
    assert second["start"] == pytest.approx(2.125, abs=1e-3) and second["end"] < 4.0  # padded, for previews
    assert Path(second["still"]).is_file() and second["still"].endswith(".jpg")

    FakeDetector.calls = 0
    code, again = _search([_episode("ep-a", episodes["a"], 4)], root, [red], search_id="s2")
    assert FakeDetector.calls == 0  # the reference picture's heads and fingerprints were saved
    cached = [line for line in again if line["type"] == "clip"]
    assert code == 0 and len(cached) == 4 and all(line["cached"] for line in cached)
    assert all(line["searchId"] == "s2" for line in cached)
    assert {line["clipId"]: line["score"] for line in cached} == {k: v["score"] for k, v in clips.items()}


def test_scene_without_a_character_never_matches_even_against_its_own_colour(episodes, tmp_path):
    """Fix (a): the green scene has no character. A green reference (which has
    one) would match its whole frame perfectly; it must score 0 instead."""
    green = _picture(tmp_path, "green.png", (0, 128, 0))
    code, lines = _search([_episode("ep-a", episodes["a"], 4)], tmp_path / "cache", [green])
    assert code == 0, lines[-1]
    clips = {line["clipId"]: line for line in lines if line["type"] == "clip"}
    assert clips["3"]["status"] == "no-character" and clips["3"]["score"] == 0.0
    assert all(clips[n]["status"] == "scored" for n in ("0", "1", "2"))


def test_reference_picture_without_a_character_is_refused(episodes, tmp_path):
    """Fix (b): no whole-picture comparison, a clear message instead."""
    black = _picture(tmp_path, "black.png", (0, 0, 0))
    code, lines = _search([_episode("ep-a", episodes["a"], 4)], tmp_path / "cache", [black])
    assert code == 1
    assert not [line for line in lines if line["type"] == "clip"]
    error = lines[-1]
    assert error["type"] == "search-error" and error["code"] == "no-character-in-reference"
    assert error["message"] == NO_CHARACTER_MESSAGE and error["reference"] == black


def test_search_covers_several_episodes_and_skips_a_missing_file(episodes, tmp_path):
    red = _picture(tmp_path, "red.png", (255, 0, 0))
    request = [_episode("ep-a", episodes["a"], 4), _episode("gone", tmp_path / "missing.mkv", 2),
               _episode("ep-b", episodes["b"], 2)]
    code, lines = _search(request, tmp_path / "cache", [red])
    assert code == 0, lines[-1]
    assert [line["episodeId"] for line in lines if line["type"] == "episode-error"] == ["gone"]
    found = {(line["episodeId"], line["clipId"]) for line in lines if line["type"] == "clip"}
    assert found == {("ep-a", "0"), ("ep-a", "1"), ("ep-a", "2"), ("ep-a", "3"), ("ep-b", "0"), ("ep-b", "1")}
    assert lines[-1]["type"] == "done" and lines[-1]["scored"] == 6


def test_scan_scores_live_once_a_search_is_set(episodes, tmp_path):
    red = _picture(tmp_path, "red.png", (255, 0, 0))
    commands = queue.Queue()
    commands.put({"type": "set-search", "searchId": "live", "images": [red]})
    code, lines = _scan(episodes["a"], tmp_path / "cache", commands=commands)
    assert code == 0, lines[-1]
    assert [line["searchId"] for line in lines if line["type"] == "live-search"] == ["live"]
    clips = [line for line in lines if line["type"] == "clip"]
    assert sorted(line["clipId"] for line in clips) == ["0", "1", "2", "3"]
    assert all(line["searchId"] == "live" and line["episodeId"] == "ep-a" for line in clips)
    assert lines[-1]["liveSearchId"] == "live"
    # The live scores were saved: the same search afterwards replays them.
    code, again = _search([_episode("ep-a", episodes["a"], 4)], tmp_path / "cache", [red])
    assert all(line["cached"] for line in again if line["type"] == "clip")


def test_scan_with_a_search_in_the_request_and_a_bad_reference_keeps_scanning(episodes, tmp_path):
    black = _picture(tmp_path, "black.png", (0, 0, 0))
    code, lines = _scan(episodes["b"], tmp_path / "cache", episode_id="ep-b", count=2,
                        search={"searchId": "bad", "images": [black]})
    assert code == 0, lines[-1]
    errors = [line for line in lines if line["type"] == "search-error"]
    assert errors and errors[0]["code"] == "no-character-in-reference" and errors[0]["episodeId"] == "ep-b"
    assert lines[-1]["type"] == "done" and lines[-1]["scanned"] == 2
    assert not [line for line in lines if line["type"] == "clip"]


def test_scan_progress_names_its_step_reading_stills_then_recognising_characters(episodes, tmp_path):
    code, lines = _scan(episodes["a"], tmp_path / "cache")
    assert code == 0, lines[-1]
    progress = [line for line in lines if line["type"] == "progress"]
    steps = [line["step"] for line in progress]
    assert steps[0] == "stills" and steps[-1] == "characters"
    assert steps == sorted(steps, key=["stills", "characters"].index)  # never back to stills
    assert progress[0]["percent"] == 0.0 and progress[-1]["percent"] == 100.0
    assert progress[-1]["stillsDone"] == 4 and progress[-1]["done"] == 4
    # Resumed with every scene's stills saved: straight to recognising characters.
    code, again = _scan(episodes["a"], tmp_path / "cache")
    assert code == 0 and [line for line in again if line["type"] == "progress"][-1]["step"] == "characters"


def test_scan_cancel_stops_with_a_cancelled_line(episodes, tmp_path):
    token = CancelToken()
    lines = []

    def emit(payload):
        lines.append(payload)
        if payload["type"] == "progress" and payload.get("stage") == "scan":
            token.cancel()

    code, _ = _scan(episodes["a"], tmp_path / "cache", cancel=token, emit=emit)
    assert code == 2 and lines[-1]["type"] == "cancelled" and lines[-1]["episodeId"] == "ep-a"


def test_damaged_episode_gets_a_readable_message(tmp_path):
    from amv_charsearch.jobs import UNREADABLE_MESSAGE

    broken = tmp_path / "broken.mkv"
    broken.write_bytes(b"\x00" * 4096)  # like an unfinished download
    lines, emit = _collect()
    code = run_scan({"episodeId": "x", "episode": str(broken), "scenes": _scenes(1), "device": "cpu",
                     "matcher": "colour-standin", "cacheRoot": str(tmp_path / "cache")}, emit,
                    detector_factory=FakeDetector)
    assert code == 1 and lines[-1]["type"] == "error"
    assert lines[-1]["message"] == UNREADABLE_MESSAGE and lines[-1]["detail"]


class FakeFaceFinder:
    """Red stills show a clear face in the middle, blue ones none."""

    device = "cpu"
    providers = ["FakeProvider"]

    def prepare_input(self, image):
        return np.asarray(image.convert("RGB"), dtype=np.float32).reshape(-1, 3).mean(axis=0)

    def detect_prepared(self, inputs, sizes, confidence=None, iou=None):
        found = []
        for (r, _g, _b), (w, h) in zip(inputs, sizes):
            face = [w // 2 - 8, h // 2 - 8, w // 2 + 8, h // 2 + 8]
            found.append([(face, "face", 0.8)] if r > 150 else [])
        return found


def test_face_check_after_a_scan_flags_heads_on_scene_lines_and_never_reruns(episodes, tmp_path):
    from amv_charsearch.jobs import app_clip_line, app_settings, episode_source, run_faces
    from amv_charsearch.pipeline import Engine

    root = tmp_path / "cache"
    code, lines = _scan(episodes["a"], root)
    assert code == 0, lines[-1]
    request = {"episodeId": "ep-a", "episode": str(episodes["a"]), "scenes": _scenes(4), "fps": 23.976,
               "device": "cpu", "cacheRoot": str(root)}
    lines, emit = _collect()
    code = run_faces(request, emit, None, detector_factory=FakeFaceFinder)
    assert code == 0, lines[-1]
    done = lines[-1]
    # Red, blue, red scenes have a head on each of 3 stills; the green one has none.
    assert done["type"] == "done" and done["scenes"] == 4 and done["heads"] == 9 and done["noFaceHeads"] == 3
    assert [line for line in lines if line["type"] == "progress"][-1]["stage"] == "faces"

    lines, emit = _collect()
    assert run_faces(request, emit, None, detector_factory=FakeFaceFinder) == 0
    assert lines[-1]["type"] == "done" and lines[-1]["alreadyDone"] is True  # saved with the scan

    engine = Engine(app_settings({**request, "matcher": "colour-standin"}))
    source, windows = episode_source(request)
    engine.probe(source)
    heads = [{"frame": 0, "cutout": 0, "box": [40, 30, 120, 90], "junk": []}]
    flagged = {}
    for clip_id in ("0", "1"):
        line = {"type": "clip", "searchId": "s", "status": "scored", "best": None, "detail": {"heads": heads}}
        flagged[clip_id] = app_clip_line(engine, source, "ep-a", windows[clip_id], line)["detail"]["heads"][0]
    assert flagged["0"]["face"] is True and flagged["1"]["face"] is False  # red scene, blue scene
    engine.close()


def test_face_check_cancel_stops_with_a_cancelled_line(episodes, tmp_path):
    from amv_charsearch.jobs import run_faces

    root = tmp_path / "cache"
    assert _scan(episodes["a"], root)[0] == 0
    token = CancelToken()
    token.cancel()
    lines, emit = _collect()
    request = {"episodeId": "ep-a", "episode": str(episodes["a"]), "scenes": _scenes(4), "fps": 23.976,
               "device": "cpu", "cacheRoot": str(root)}
    assert run_faces(request, emit, token, detector_factory=FakeFaceFinder) == 2
    assert lines[-1]["type"] == "cancelled" and lines[-1]["episodeId"] == "ep-a"


def test_bad_scan_request_fails_clearly(tmp_path):
    lines, emit = _collect()
    code = run_scan({"episodeId": "x", "episode": str(tmp_path / "nope.mkv"), "scenes": _scenes(1)}, emit,
                    detector_factory=FakeDetector)
    assert code == 1 and lines[-1]["type"] == "error" and "not found" in lines[-1]["message"]
