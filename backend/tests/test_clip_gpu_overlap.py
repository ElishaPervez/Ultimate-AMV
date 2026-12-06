"""GPU scene detection can score frames while the card's video decoder is still
working (a development switch, off by default). No graphics card here: a small
stand-in model runs on the processor, and a stand-in process plays ffmpeg."""

from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from clip_cli import FRAME_H, FRAME_W, VideoInfo

torch = pytest.importorskip("torch")

BATCH, OVERLAP = 100, 50


class _Model:
    """Scores depend on what is in the window, how long it is and where each
    frame sits in it, so a window cut differently gives different scores."""

    def __init__(self, fail_first=None):
        self.windows = []
        self.fail = fail_first

    def __call__(self, tensor):
        if self.fail is not None:
            error, self.fail = self.fail, None
            raise error
        length = tensor.shape[1]
        self.windows.append(length)
        level = tensor.float().mean(dim=(2, 3, 4))
        place = torch.arange(length, dtype=torch.float32, device=tensor.device)[None]
        logits = (level - level.mean()) / 16.0 + place * 0.013 - length * 0.011
        return logits[..., None], None


class _Ffmpeg:
    def __init__(self, payload, returncode=0):
        import io

        self.stdout = io.BytesIO(payload)
        self.stderr = io.BytesIO(b"")
        self.returncode = returncode

    def wait(self):
        return self.returncode

    def kill(self):
        pass


def _frames(count, seed=5):
    rng = np.random.default_rng(seed)
    levels = rng.integers(0, 256, size=count // 20 + 1)
    frames = np.zeros((count, FRAME_H, FRAME_W, 3), dtype=np.uint8)
    for index in range(count):
        frames[index] = levels[index // 20]
    return frames


def _expected_scores(frames):
    """The plain loop: every window of the finished episode, averaged."""
    model = _Model()
    scores = np.zeros(len(frames), dtype=np.float32)
    counts = np.zeros(len(frames), dtype=np.float32)
    for start in range(0, len(frames), BATCH - OVERLAP):
        batch = frames[start:start + BATCH]
        logits, _ = model(torch.from_numpy(batch[None].copy()))
        scores[start:start + len(batch)] += torch.sigmoid(logits).numpy().reshape(-1)
        counts[start:start + len(batch)] += 1
    return scores / np.maximum(counts, 1), model.windows


def _run(tmp_path, frames, model, returncode=0, software=None):
    """extract_gpu on a stand-in decode. Returns (scores, events, progress)."""
    import clip_cli  # here, as patch() sees it: another test may have imported it anew

    seen, events, percents = {}, [], []

    def emit(payload):
        if payload.get("type") == "progress":
            percents.append(payload["percent"])
            if payload["message"].startswith("Decoded ") and "/" not in payload["message"]:
                events.append(("decoded", len(model.windows)))
        elif payload.get("type") == "log":
            events.append(("log", payload["message"]))

    def cuts(mask, scores, *rest):
        seen["scores"] = scores.copy()
        return []

    def software_decode(*args):
        events.append(("software", len(model.windows)))
        assert software is not None, "software decode was not expected"
        return software

    info = VideoInfo(codec="h264", fps=24.0, duration=len(frames) / 24.0, width=1920, height=1080)
    with patch("clip_cli.require_tool", return_value="ffmpeg"), \
            patch("clip_cli._scoring_device", return_value=(torch.device("cpu"), "stand-in")), \
            patch("clip_cli.subprocess.Popen", return_value=_Ffmpeg(frames.tobytes(), returncode)), \
            patch("clip_cli.decode_frames_cpu", side_effect=software_decode), \
            patch("clip_cli.boundary_frames_to_seconds", side_effect=cuts), \
            patch("clip_cli.emit", side_effect=emit):
        clip_cli.extract_gpu(tmp_path / "v.mp4", info, 0.5, 0.35, BATCH, OVERLAP, 0.0, model=model)
    return seen["scores"], events, percents


@pytest.mark.parametrize("count", [1, 49, 50, 51, 99, 100, 101, 149, 150, 151, 511, 512, 513, 1337])
def test_scoring_while_decoding_gives_exactly_the_same_scores(tmp_path, monkeypatch, count):
    monkeypatch.setenv("AMV_DEV_GPU_OVERLAP", "on")
    frames = _frames(count)
    expected, windows = _expected_scores(frames)
    model = _Model()

    scores, _events, percents = _run(tmp_path, frames, model)

    assert np.array_equal(scores, expected)
    assert model.windows == windows
    assert percents == sorted(percents), "the progress bar must never go back"


def test_windows_are_scored_before_the_decode_has_finished(tmp_path, monkeypatch):
    monkeypatch.setenv("AMV_DEV_GPU_OVERLAP", "on")
    model = _Model()

    _scores, events, _percents = _run(tmp_path, _frames(1337), model)

    scored_by_end_of_decode = next(count for name, count in events if name == "decoded")
    assert scored_by_end_of_decode == 25  # every window whose 100 frames had arrived
    assert len(model.windows) == 27


@pytest.mark.parametrize("value", [None, "off"])
def test_without_the_dev_switch_nothing_is_analyzed_until_the_decode_is_done(tmp_path, monkeypatch, value):
    if value is None:
        monkeypatch.delenv("AMV_DEV_GPU_OVERLAP", raising=False)
    else:
        monkeypatch.setenv("AMV_DEV_GPU_OVERLAP", value)
    frames = _frames(1337)
    model = _Model()

    scores, events, _percents = _run(tmp_path, frames, model)

    assert next(count for name, count in events if name == "decoded") == 0
    assert np.array_equal(scores, _expected_scores(frames)[0])


def test_a_decode_that_fails_partway_throws_away_what_was_scored(tmp_path, monkeypatch):
    monkeypatch.setenv("AMV_DEV_GPU_OVERLAP", "on")
    broken, software = _frames(700, seed=1), _frames(900, seed=2)
    model = _Model()

    scores, events, _percents = _run(tmp_path, broken, model, returncode=1, software=software)

    assert next(count for name, count in events if name == "software") > 0  # something had been scored
    assert np.array_equal(scores, _expected_scores(software)[0])
    assert any(name == "log" and "software decode" in text for name, text in events)


def test_a_model_failure_during_the_decode_is_redone_afterwards_not_blamed_on_the_decoder(tmp_path, monkeypatch):
    monkeypatch.setenv("AMV_DEV_GPU_OVERLAP", "on")
    frames = _frames(900)
    model = _Model(fail_first=RuntimeError("CUDA out of memory. Tried to allocate 1.00 GiB"))

    scores, events, _percents = _run(tmp_path, frames, model)

    assert np.array_equal(scores, _expected_scores(frames)[0])
    logs = [text for name, text in events if name == "log"]
    assert len(logs) == 1 and "analyzing again" in logs[0]


def test_a_card_fault_during_the_decode_is_raised_as_it_is(tmp_path, monkeypatch):
    monkeypatch.setenv("AMV_DEV_GPU_OVERLAP", "on")
    fault = RuntimeError("CUDA error: an illegal memory access was encountered")

    with pytest.raises(RuntimeError) as raised:
        _run(tmp_path, _frames(900), _Model(fail_first=fault))

    assert raised.value is fault  # the server recognises it and starts a fresh process
