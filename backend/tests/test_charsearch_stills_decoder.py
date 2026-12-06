"""Character Search stills decoded on the graphics card's video decoder.

Approved 2026-11-28 for the stills the models look at, and only those
(Scene Splitter keeps software decoding for cutting, seeking and previews).
The card's stills must be the same pictures as the processor's; a card
decoder that cannot read the episode falls back to the processor with one
log line and no lost still; processor-only setups never use it.

The fallback tests replace the ffmpeg reader with a fake. The last tests run
real ffmpeg on generated H.264 and 10-bit HEVC videos and compare every
still byte for byte; they skip on a PC without a usable NVIDIA video decoder.
"""

import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from amv_charsearch import frames, gpu_runtime, pipeline  # noqa: E402

FPS = 24.0
INFO = {"fps": FPS, "start_time": 0.0}
SIZE = (8, 6)


def test_the_card_decoder_is_asked_for_before_the_input_and_only_when_wanted():
    software = frames.chunk_command("ffmpeg", "ep.mkv", [10.0], FPS, 0.0, (1280, 720))
    hardware = frames.chunk_command("ffmpeg", "ep.mkv", [10.0], FPS, 0.0, (1280, 720), hardware=True)
    assert "-hwaccel" not in software
    at = hardware.index("-hwaccel")
    assert hardware[at + 1] == "cuda" and at < hardware.index("-ss") < hardware.index("-i")
    # Frames come back to system memory: the same processor filters pick, scale and convert them.
    assert "-hwaccel_output_format" not in hardware
    assert hardware[hardware.index("-vf") + 1] == software[software.index("-vf") + 1]
    assert [part for part in hardware if part not in ("-hwaccel", "cuda")] == software


def _fake_reader(monkeypatch, hardware_gives, software_gives=None):
    """read_chunk stand-in. hardware_gives / software_gives: a function of the
    wanted time saying whether that decoder delivers its frame."""
    software_gives = software_gives or (lambda t: True)
    calls = []

    def read_chunk(command, times, fps, start_time, size, cancelled=lambda: False, on_start=None, **_):
        hardware = "-hwaccel" in command
        calls.append(("gpu" if hardware else "cpu", sorted(times)))
        gives = hardware_gives if hardware else software_gives
        for t in sorted(set(round(float(t), 6) for t in times)):
            if gives(t):
                yield t, np.full((size[1], size[0], 3), int(t * 10) % 256, np.uint8), ""
            else:
                yield t, None, "no-frame"

    monkeypatch.setattr(frames, "read_chunk", read_chunk)
    return calls


def _read(times, hardware):
    decoder, logs = {"hardware": hardware}, []
    got = {t: (array, reason) for t, _tags, array, reason in frames.read_frames(
        "ep.mkv", [(t, n) for n, t in enumerate(times)], INFO, SIZE, workers=2, ffmpeg="ffmpeg",
        decoder=decoder, log=logs.append)}
    return got, decoder, logs


TIMES = [1.0, 2.0, 3.0, 20.0, 21.0, 40.0]   # three reading chunks


def test_a_card_decoder_that_reads_nothing_hands_over_to_the_processor(monkeypatch):
    calls = _fake_reader(monkeypatch, hardware_gives=lambda t: False)
    got, decoder, logs = _read(TIMES, hardware=True)
    assert sorted(got) == TIMES and all(array is not None for array, _ in got.values())
    assert decoder == {"hardware": False, "fellBack": True}
    assert len(logs) == 1 and "decoded on the processor" in logs[0]
    # Every chunk the card failed was read again in software; once the card
    # was found unusable the remaining chunks went straight to the processor.
    assert {tuple(times) for kind, times in calls if kind == "cpu"} == {(1.0, 2.0, 3.0), (20.0, 21.0), (40.0,)}


def test_a_still_the_card_missed_is_retried_in_software_and_the_card_stays_on(monkeypatch):
    calls = _fake_reader(monkeypatch, hardware_gives=lambda t: t != 21.0)
    got, decoder, logs = _read(TIMES, hardware=True)
    assert all(array is not None for array, _ in got.values())
    assert decoder == {"hardware": True, "fellBack": False} and logs == []
    assert ("cpu", [21.0]) in calls and sum(1 for kind, _ in calls if kind == "cpu") == 1


def test_a_still_that_does_not_exist_is_reported_missing_without_blaming_the_card(monkeypatch):
    past_the_end = 40.0
    _fake_reader(monkeypatch, hardware_gives=lambda t: t != past_the_end, software_gives=lambda t: t != past_the_end)
    got, decoder, logs = _read(TIMES, hardware=True)
    assert got[past_the_end][0] is None and got[past_the_end][1] == frames.UNAVAILABLE_REASON["no-frame"]
    assert decoder["hardware"] is True and logs == []


def test_processor_decoding_never_asks_for_the_card(monkeypatch):
    calls = _fake_reader(monkeypatch, hardware_gives=lambda t: True)
    got, decoder, _ = _read(TIMES, hardware=False)
    assert all(array is not None for array, _ in got.values())
    assert {kind for kind, _ in calls} == {"cpu"}


class _Settings:
    def __init__(self, device):
        self.device, self.workers = device, 4


def _engine(device):
    engine = pipeline.Engine.__new__(pipeline.Engine)
    engine.settings, engine.log = _Settings(device), lambda message: None
    return engine


def test_only_the_graphics_card_route_on_a_new_enough_card_decodes_stills_on_it(monkeypatch):
    import amv_audio.cuda_card as cuda_card

    monkeypatch.delenv(pipeline.STILLS_DECODER_ENV, raising=False)
    monkeypatch.setattr(gpu_runtime, "decoders_fit", lambda count, log=None: True)
    monkeypatch.setattr(gpu_runtime, "card_too_old", lambda: False)
    monkeypatch.setattr(cuda_card, "compute_capability", lambda: (12, 0))
    assert _engine("gpu").stills_on_card("hevc") is True
    assert _engine("gpu").stills_on_card("h264") is False    # a tie on the processor: not worth the graphics memory
    assert _engine("gpu").stills_on_card("av1") is False     # measured slower on the card
    assert _engine("gpu").stills_on_card(None) is False
    assert _engine("cpu").stills_on_card("hevc") is False    # processor setting / processor-only setup
    monkeypatch.setattr(cuda_card, "compute_capability", lambda: None)
    assert _engine("gpu").stills_on_card("hevc") is False    # no NVIDIA card
    monkeypatch.setattr(cuda_card, "compute_capability", lambda: (6, 1))
    monkeypatch.setattr(gpu_runtime, "card_too_old", lambda: True)
    assert _engine("gpu").stills_on_card("hevc") is False    # GTX 10 and older stay on the processor
    monkeypatch.setattr(cuda_card, "compute_capability", lambda: (12, 0))
    monkeypatch.setattr(gpu_runtime, "card_too_old", lambda: False)
    monkeypatch.setattr(gpu_runtime, "decoders_fit", lambda count, log=None: False)
    assert _engine("gpu").stills_on_card("hevc") is False    # no room next to the models
    monkeypatch.setattr(gpu_runtime, "decoders_fit", lambda count, log=None: True)
    monkeypatch.setenv(pipeline.STILLS_DECODER_ENV, "cpu")
    assert _engine("gpu").stills_on_card("hevc") is False    # development switch


# -- real ffmpeg: the card's stills are the processor's stills -------------------

def _ffmpeg_with_card_decoder():
    try:
        ffmpeg = frames.find_tool("ffmpeg")
    except FileNotFoundError:
        pytest.skip("ffmpeg is not available")
    from amv_audio.cuda_card import card_too_old, compute_capability

    capability = compute_capability()
    if capability is None or card_too_old(capability):
        pytest.skip("no NVIDIA video decoder the app would use")
    return ffmpeg


@pytest.mark.parametrize("codec", [["-c:v", "libx264", "-pix_fmt", "yuv420p"],
                                   ["-c:v", "libx265", "-pix_fmt", "yuv420p10le", "-x265-params", "log-level=error"]],
                         ids=["h264", "hevc-10bit"])
def test_card_decoded_stills_are_byte_identical_to_processor_stills(tmp_path, codec):
    ffmpeg = _ffmpeg_with_card_decoder()
    video = tmp_path / "episode.mkv"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi",
                    "-i", "testsrc2=s=1920x1080:r=24000/1001:d=12", *codec, "-g", "48", str(video)],
                   check=True, stdin=subprocess.DEVNULL, timeout=300)
    info = frames.probe_video(video)
    size = frames.output_size(info["width"], info["height"])
    times = [t for start in (0.5, 3.0, 7.0, 10.0) for t in frames.sample_times(start, start + 1.5)]
    results = {}
    for hardware in (False, True):
        decoder = {"hardware": hardware}
        results[hardware] = {t: array for t, _tags, array, _reason in frames.read_frames(
            video, [(t, n) for n, t in enumerate(times)], info, size, ffmpeg=ffmpeg, decoder=decoder)}
        if hardware and decoder["fellBack"]:
            pytest.skip("this PC's video decoder could not read the test video")
    software, card = results[False], results[True]
    assert sorted(software) == sorted(card) and len(software) == len(set(times))
    for t in software:
        assert software[t] is not None and card[t] is not None
        assert software[t].tobytes() == card[t].tobytes(), f"still at {t} s differs"
