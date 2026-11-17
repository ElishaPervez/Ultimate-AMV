"""Character search: the CCIP matcher.

No network, no GPU, no real CCIP model: preprocessing, the compare step and
the score conversion are checked on fixed numbers, and the pipeline tests
replace the feature model with a fake that turns a picture's mean colour
into 768 numbers (and counts how often it runs).
"""

import json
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
from amv_charsearch.matchers import available_matchers, ccip  # noqa: E402
from amv_charsearch.matchers.base import ClipNumbers, ClipView, CutoutView, FrameView, MatcherContext  # noqa: E402
from amv_charsearch.search import run_search  # noqa: E402

CUTOFF = ccip.VARIANTS[ccip.DEFAULT_VARIANT]["cutoff"]


# -- pure pieces ----------------------------------------------------------------

def test_ccip_is_registered_and_not_a_stand_in():
    assert "ccip" in available_matchers()
    assert ccip.CcipMatcher.stand_in is False and ccip.CcipMatcher.keeps_numbers is True


def test_preprocess_shape_range_and_normalisation():
    white = ccip.preprocess(Image.new("RGB", (123, 457), (255, 255, 255)))
    black = ccip.preprocess(Image.new("L", (50, 20), 0))  # grey input becomes RGB
    assert white.shape == (3, 384, 384) and white.dtype == np.float32
    assert black.shape == (3, 384, 384)
    expected_white = (1.0 - ccip.MEAN) / ccip.STD
    expected_black = (0.0 - ccip.MEAN) / ccip.STD
    assert np.allclose(white[:, 10, 10], expected_white, atol=1e-5)
    assert np.allclose(black[:, 10, 10], expected_black, atol=1e-5)
    noisy = Image.fromarray(np.random.default_rng(1).integers(0, 256, (90, 60, 3), dtype=np.uint8))
    data = ccip.preprocess(noisy)
    assert data.min() >= expected_black.min() - 1e-5 and data.max() <= expected_white.max() + 1e-5


def test_compare_step_on_fixed_numbers():
    a = np.zeros((3, 768), dtype=np.float32)
    a[0, 0] = 1.0           # direction x
    a[1, 0] = 5.0           # same direction, longer: length must not matter
    a[2, 1] = 2.0           # orthogonal
    b = np.zeros((2, 768), dtype=np.float32)
    b[0, 0] = 3.0
    b[1, 0] = -1.0          # opposite
    d = ccip.differences(a, b)
    assert d.shape == (3, 2)
    assert np.allclose(d[:, 0], [0.0, 0.0, 0.5], atol=1e-6)
    assert np.allclose(d[:, 1], [1.0, 1.0, 0.5], atol=1e-6)
    assert ccip.differences(np.zeros((0, 768)), b).shape == (0, 2)


def test_difference_to_score_is_monotonic_and_puts_the_cutoff_at_one_half():
    assert ccip.difference_to_score(0.0, CUTOFF) == 1.0
    assert ccip.difference_to_score(CUTOFF, CUTOFF) == pytest.approx(0.5)
    assert ccip.difference_to_score(2 * CUTOFF, CUTOFF) == 0.0
    assert ccip.difference_to_score(0.9, CUTOFF) == 0.0
    values = [ccip.difference_to_score(d, CUTOFF) for d in np.linspace(0, 1, 101)]
    assert all(x >= y for x, y in zip(values, values[1:]))
    assert ccip.score_to_difference(0.5, CUTOFF) == pytest.approx(CUTOFF)
    assert ccip.CcipMatcher.default_threshold == 0.5


def test_each_variant_has_its_own_cutoff():
    assert ccip.VARIANTS["ccip-caformer-24-randaug-pruned"]["cutoff"] == pytest.approx(0.178475, abs=1e-6)
    assert ccip.VARIANTS["ccip-caformer_b36-24"]["cutoff"] == pytest.approx(0.213231, abs=1e-6)
    b36 = ccip.CcipMatcher({"variant": "ccip-caformer_b36-24"}, MatcherContext(device="cpu"))
    assert b36.cutoff == pytest.approx(0.213231, abs=1e-6)
    with pytest.raises(ValueError):
        ccip.CcipMatcher({"variant": "nope"}, MatcherContext(device="cpu"))
    with pytest.raises(ValueError):
        ccip.CcipMatcher({"combine": "nope"}, MatcherContext(device="cpu"))


def test_model_files_use_the_detector_download_mechanism():
    spec = ccip.model_spec(ccip.DEFAULT_VARIANT, "feat")
    assert spec.url.endswith("/ccip-caformer-24-randaug-pruned/model_feat.onnx")
    assert spec.relative_path.startswith("models/deepghs/") and spec.size == 150248245
    big = ccip.model_spec("ccip-caformer_b36-24", "feat")
    assert big.relative_path == "models/deepghs/ccip-caformer_b36-24/model_feat.onnx" and big.size == 383591416
    assert len(big.sha256) == 64


# -- reference rule, combining, no cutouts ----------------------------------------

def _vec(direction):
    v = np.zeros(768, dtype=np.float32)
    v[direction] = 1.0
    return v


def _view(clip_id, rows, feats):
    return ClipView(clip_id, clip_id, 0.0, 1.0, [], [],
                    numbers=ClipNumbers(arrays={"features": np.stack(feats) if feats else np.zeros((0, 768), np.float32)},
                                        meta={"rows": rows}))


def test_reference_keeps_the_largest_cutout_per_frame():
    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    ref = _view("r", [[0, 0, 100], [0, 1, 900], [1, 0, 50]], [_vec(0), _vec(1), _vec(2)])
    prepared = matcher.prepare_reference([ref])
    assert prepared["rows"] == [["r", 0, 1], ["r", 1, 0]]
    assert np.array_equal(prepared["features"], np.stack([_vec(1), _vec(2)]))
    every = ccip.CcipMatcher({"reference": "all"}, MatcherContext(device="cpu")).prepare_reference([ref])
    assert len(every["features"]) == 3


def test_score_uses_the_best_cutout_and_keeps_the_raw_difference():
    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    reference = matcher.prepare_reference([_view("r", [[0, 0, 10]], [_vec(0)])])
    near = _vec(0) * 0.8 + _vec(5) * 0.2
    clip = _view("c", [[0, 0, 10], [2, 1, 10]], [_vec(3), near])
    (result,) = matcher.score(reference, [clip])
    expected = float(ccip.differences(near[None], _vec(0)[None])[0, 0])
    assert result.frame == 2 and result.cutout == 1
    assert result.detail["difference"] == pytest.approx(expected, abs=1e-5)
    assert result.detail["cutoff"] == pytest.approx(CUTOFF)
    assert result.score == pytest.approx(ccip.difference_to_score(expected, CUTOFF), abs=1e-4)

    mean = ccip.CcipMatcher({"combine": "frame-mean"}, MatcherContext(device="cpu"))
    (averaged,) = mean.score(reference, [clip])
    assert averaged.detail["difference"] == pytest.approx((0.5 + expected) / 2, abs=1e-5)
    assert averaged.score < result.score


def test_clip_without_any_numbers_scores_zero_without_error():
    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    reference = matcher.prepare_reference([_view("r", [[0, 0, 10]], [_vec(0)])])
    (result,) = matcher.score(reference, [_view("empty", [], [])])
    assert result.score == 0.0 and result.error is None


def test_describe_never_runs_the_model_on_whole_frames(monkeypatch):
    seen = []
    monkeypatch.setattr(ccip.CcipMatcher, "features", lambda self, images: seen.extend(images) or (
        np.stack([_vec(n) for n in range(len(images))]) if images else np.zeros((0, 768), np.float32)))
    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    picture = Image.new("RGB", (64, 36), (10, 20, 30))
    frame_views = [FrameView(n, float(n), 64, 36, load=picture.copy) for n in range(2)]
    empty = ClipView("a", "a", 0.0, 1.0, frame_views, [])
    cut = CutoutView(1, 0, "person", 0.9, [0, 0, 20, 20], [0, 0, 22, 22], load=picture.copy)
    busy = ClipView("b", "b", 0.0, 1.0, frame_views, [cut])
    first, second = matcher.describe_many([empty, busy])
    assert first.meta["rows"] == [] and len(first.arrays["features"]) == 0
    assert second.meta["rows"] == [[1, 0, 400]] and len(second.arrays["features"]) == 1
    assert len(seen) == 1  # only the cutout went through the model
    busy.numbers, empty.numbers = second, first
    reference = matcher.prepare_reference([busy])
    (result,) = matcher.score(reference, [empty])
    assert result.score == 0.0 and result.detail["reason"] == "no character found"


def test_whole_frame_rows_saved_by_older_versions_never_match():
    """Fix (a): numbers saved before the fix hold whole-frame rows (cutout
    None). Even a whole frame identical to the reference must not match."""
    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    reference = matcher.prepare_reference([_view("r", [[0, 0, 10]], [_vec(0)])])
    old_whole = _view("old", [[0, None, 999], [1, None, 999]], [_vec(0), _vec(0)])
    (result,) = matcher.score(reference, [old_whole])
    assert result.score == 0.0 and result.detail["reason"] == "no character found"
    mixed = _view("mixed", [[0, None, 999], [1, 0, 10]], [_vec(0), _vec(4)])
    (result,) = matcher.score(reference, [mixed])
    assert result.frame == 1 and result.cutout == 0  # judged on its cutout only
    assert result.score < 0.5


def test_reference_without_any_character_is_refused():
    """Fix (b): a reference with no cutout is refused, never compared whole."""
    from amv_charsearch.pipeline import NO_CHARACTER_MESSAGE, NoCharacterInReference

    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    with pytest.raises(NoCharacterInReference, match="No character found in this image") as caught:
        matcher.prepare_reference([_view("r", [], [])])
    assert str(caught.value) == NO_CHARACTER_MESSAGE and caught.value.reference == "r"
    with pytest.raises(NoCharacterInReference):  # whole-frame rows only, saved by an older version
        matcher.prepare_reference([_view("w", [[0, None, 99]], [_vec(0)])])
    good = _view("g", [[0, 0, 10]], [_vec(0)])
    with pytest.raises(NoCharacterInReference) as caught:  # one bad picture among good ones is named
        matcher.prepare_reference([good, _view("bad.png", [], [])])
    assert caught.value.reference == "bad.png"


# -- several characters: per-person assignment ----------------------------------------

def _mix(a, b, weight):
    """A face that is mostly direction a with a little of direction b."""
    return _vec(a) * weight + _vec(b) * (1.0 - weight)


def _cast(matcher, *directions):
    return matcher.prepare_cast([[_view(f"r{n}", [[0, 0, 10]], [_vec(d)])] for n, d in enumerate(directions)])


def test_one_face_counts_for_one_character_only():
    """A face very close to Kaguya (0) and still close enough to Miyuki (1) to
    pass on its own goes to Kaguya only; Miyuki is not 'found' in a scene
    that holds just that face."""
    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    cast = _cast(matcher, 0, 1)
    face = _mix(0, 1, 0.52)
    alone = float(ccip.differences(face[None], _vec(1)[None])[0, 0])
    assert ccip.difference_to_score(alone, CUTOFF) > 0.5  # it would pass for Miyuki on its own
    (result,) = matcher.score(cast, [_view("c", [[0, 0, 10]], [face])])
    kaguya, miyuki = result.detail["characters"]
    assert kaguya["score"] > 0.5 and (kaguya["frame"], kaguya["cutout"]) == (0, 0)
    assert miyuki == {"score": 0.0}


def test_two_people_in_a_scene_are_shared_out_one_each():
    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    cast = _cast(matcher, 0, 1, 2)
    # Still 0: Kaguya; still 2: Miyuki next to a stranger (direction 7).
    clip = _view("c", [[0, 0, 10], [2, 0, 10], [2, 1, 10]], [_mix(0, 7, 0.9), _mix(1, 7, 0.8), _vec(7)])
    (result,) = matcher.score(cast, [clip])
    kaguya, miyuki, third = result.detail["characters"]
    assert (kaguya["frame"], kaguya["cutout"]) == (0, 0) and kaguya["score"] > 0.5
    assert (miyuki["frame"], miyuki["cutout"]) == (2, 0) and miyuki["score"] > 0.5
    assert third["score"] < 0.5  # the stranger is closest to nobody well enough
    assert result.score == pytest.approx(max(kaguya["score"], miyuki["score"]), abs=1e-5)
    assert result.detail["combine"] == "assign"


def test_a_face_goes_to_its_closest_character_not_a_look_alike():
    """A Kaguya face (0.9 Kaguya) that vaguely resembles an excluded
    character is counted for Kaguya; the excluded character scores from its
    own closest people only."""
    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    cast = _cast(matcher, 0, 1)
    clip = _view("c", [[1, 0, 10]], [_mix(0, 1, 0.75)])
    (result,) = matcher.score(cast, [clip])
    kaguya, other = result.detail["characters"]
    assert kaguya["score"] > other["score"] and other["score"] == 0.0


def test_a_cast_scene_with_no_people_scores_zero_for_everyone():
    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    (result,) = matcher.score(_cast(matcher, 0, 1), [_view("empty", [], [])])
    assert result.score == 0.0 and result.detail["characters"] == [{"score": 0.0}, {"score": 0.0}]


def test_a_cast_needs_two_characters_and_names_a_picture_without_one():
    from amv_charsearch.pipeline import NoCharacterInReference

    matcher = ccip.CcipMatcher({}, MatcherContext(device="cpu"))
    with pytest.raises(ValueError):
        matcher.prepare_cast([[_view("r", [[0, 0, 10]], [_vec(0)])]])
    with pytest.raises(NoCharacterInReference) as caught:
        matcher.prepare_cast([[_view("r", [[0, 0, 10]], [_vec(0)])], [_view("empty.png", [], [])]])
    assert caught.value.reference == "empty.png"


# -- save once, compare later (pipeline, fake feature model) -----------------------

def _ffmpeg():
    """The app's own ffmpeg and ffprobe (ULTIMATE_AMV_TOOLS_DIR); skipped when absent."""
    try:
        frames.find_tool("ffprobe")
        return frames.find_tool("ffmpeg")
    except FileNotFoundError:
        pytest.skip("the app's ffmpeg / ffprobe are not available (set ULTIMATE_AMV_TOOLS_DIR)")


@pytest.fixture(scope="module")
def episode(tmp_path_factory):
    ffmpeg = _ffmpeg()
    path = tmp_path_factory.mktemp("ccip_video") / "episode.mkv"
    inputs, labels = [], []
    for number, colour in enumerate(["red", "blue", "red", "green"]):
        inputs += ["-f", "lavfi", "-i", f"color=c={colour}:s=160x120:r=24000/1001:d=2"]
        labels.append(f"[{number}:v]")
    command = [ffmpeg, "-hide_banner", "-loglevel", "error", "-y", *inputs, "-filter_complex",
               "".join(labels) + "concat=n=4:v=1:a=0[v]", "-map", "[v]", "-c:v", "mpeg4", "-q:v", "2", str(path)]
    subprocess.run(command, check=True, stdin=subprocess.DEVNULL, timeout=120)
    return path


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    import amv_audio.config as config

    monkeypatch.setattr(config, "STATE_DIR", tmp_path / "state")
    try:
        monkeypatch.setenv("ULTIMATE_AMV_TOOLS_DIR", str(Path(frames.find_tool("ffmpeg")).parent))
    except FileNotFoundError:
        pass


class FakeDetector:
    providers = ["FakeProvider"]

    def detect(self, image, confidence=None, iou=None):
        w, h = image.size
        return [([w // 4, h // 4, 3 * w // 4, 3 * h // 4], "person", 0.9)]


def _fake_features(calls):
    def features(self, images):
        calls.append(len(images))
        rows = []
        for image in images:
            mean = np.asarray(image, dtype=np.float32).reshape(-1, 3).mean(axis=0) / 255.0
            row = np.zeros(768, dtype=np.float32)
            row[:3] = mean - 0.3
            rows.append(row)
        return np.stack(rows) if rows else np.zeros((0, 768), dtype=np.float32)

    return features


def _search(path, root, reference):
    request = {
        "episode": str(path),
        "clips": [{"id": str(n), "start": n * 2.0, "end": n * 2.0 + 2.0} for n in range(4)],
        "reference": {"clipIds": list(reference), "images": []},
        "matcher": "ccip", "detector": "person", "device": "cpu", "searchId": "s", "cacheRoot": str(root),
    }
    lines = []

    def emit(payload):
        json.dumps(payload)
        lines.append(payload)

    code = run_search(request, emit, None, detector_factory=FakeDetector)
    return code, lines


def test_numbers_are_saved_once_and_a_second_search_runs_no_model(episode, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ccip.CcipMatcher, "features", _fake_features(calls))
    code, lines = _search(episode, tmp_path / "cache", ("0",))
    assert code == 0, lines[-1]
    assert lines[-1]["type"] == "done"  # nothing (not even a log line) after "done"
    clips = {line["clipId"]: line for line in lines if line["type"] == "clip"}
    assert clips["2"]["score"] > clips["1"]["score"]  # red matches red
    assert "difference" in clips["1"]["detail"] and clips["1"]["detail"]["cutoff"] == pytest.approx(CUTOFF)
    assert sum(calls) == 12  # 4 clips x 3 frames x 1 cutout
    assert lines[-1]["counts"]["numbersComputed"] == 4

    calls.clear()
    code, lines = _search(episode, tmp_path / "cache", ("1",))
    assert code == 0
    assert calls == [] and lines[-1]["counts"]["numbersComputed"] == 0
    assert lines[-1]["counts"]["numbersFromCache"] >= 4  # the reference clip is read once more for itself
    scores = {line["clipId"]: line["score"] for line in lines if line["type"] == "clip"}
    assert scores["1"] > scores["0"]


def _page_search(path, root, reference):
    """The page's many-episode search job, with CCIP on the fake feature model."""
    from amv_charsearch.jobs import run_search_many

    request = {"searchId": "s", "device": "cpu", "matcher": "ccip", "detector": "person", "cacheRoot": str(root),
               "episodes": [{"episodeId": "ep", "episode": str(path), "fps": 23.976,
                             "scenes": [{"index": n, "start": n * 2.0, "end": n * 2.0 + 2.0} for n in range(4)]}],
               "reference": reference}
    lines = []

    def emit(payload):
        json.dumps(payload)
        lines.append(payload)

    code = run_search_many(request, emit, None, detector_factory=FakeDetector)
    clips = {line["sceneIndex"]: line for line in lines if line["type"] == "clip"}
    return code, lines, clips


def test_page_search_reports_each_characters_score_per_scene(episode, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(ccip.CcipMatcher, "features", _fake_features(calls))
    monkeypatch.setattr(ccip.CcipMatcher, "model_specs", lambda self: [])
    red = tmp_path / "red.png"
    blue = tmp_path / "blue.png"
    Image.new("RGB", (64, 64), (255, 0, 0)).save(red)
    Image.new("RGB", (64, 64), (0, 0, 255)).save(blue)
    root = tmp_path / "cache"

    pair = {"characters": [{"id": "k", "images": [str(red)]}, {"id": "m", "images": [str(blue)]}]}
    code, lines, clips = _page_search(episode, root, pair)
    assert code == 0, lines[-1]
    red_scene, blue_scene = clips[0]["characters"], clips[1]["characters"]
    assert red_scene[0]["score"] > 0.9 and red_scene[1]["score"] == 0.0
    assert blue_scene[1]["score"] > 0.9 and blue_scene[0]["score"] == 0.0
    assert "characters" not in clips[0]["detail"]  # lifted to the line itself
    assert clips[3]["status"] == "scored"  # the fake detector finds someone in green too

    # Replayed from the saved scores: same numbers, no model run.
    calls.clear()
    code, lines, again = _page_search(episode, root, pair)
    assert calls == []  # the reference pictures' fingerprints were saved by the first search too
    assert again[0]["cached"] is True and again[0]["characters"] == clips[0]["characters"]

    # Card order is kept: swapping the cards swaps the scores (a separate saved file).
    swapped = {"characters": [pair["characters"][1], pair["characters"][0]]}
    code, lines, flipped = _page_search(episode, root, swapped)
    assert flipped[0]["cached"] is False
    assert flipped[0]["characters"][1]["score"] == clips[0]["characters"][0]["score"]

    # One character (the old request shape too): one entry, equal to the scene score.
    code, lines, single = _page_search(episode, root, {"images": [str(red)]})
    assert [entry["score"] for entry in single[0]["characters"]] == [single[0]["score"]]
    code, lines, as_card = _page_search(episode, root, {"characters": [{"id": "k", "images": [str(red)]}]})
    assert as_card[0]["cached"] is True  # same saved scores as the old shape
    assert as_card[0]["characters"][0]["score"] == single[0]["score"]
