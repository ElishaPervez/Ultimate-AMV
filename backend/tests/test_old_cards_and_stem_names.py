"""Cards older than GTX 16 / RTX 20 stay on the processor, and vocal
separation names every stem correctly.

Old cards: the CUDA 12 GPU runtime and the app's CUDA PyTorch only carry
complete code for compute capability 7.5 (GTX 16 / RTX 20) and newer.
Character Search, BG Remover and vocal separation therefore keep those cards
on the processor, as before the runtime pin, and the report says why.

Stem names: Kim Vocal 2 has "Vocal" in its model name, so both of its output
files used to be named "[vocals]" and the second overwrote the first.

Uses pytest's monkeypatch only (pytest-mock is not in the bundled Python).
"""

import sys
import types
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from amv_audio import cuda_card  # noqa: E402
from amv_audio import installer as installer_mod  # noqa: E402

PASCAL = (6, 1)  # GTX 10 series
VOLTA = (7, 0)
TURING = (7, 5)  # GTX 16, RTX 20
AMPERE = (8, 6)
BLACKWELL = (12, 0)  # RTX 50


@pytest.fixture
def card(monkeypatch):
    def use(capability):
        monkeypatch.setattr(cuda_card, "compute_capability", lambda: capability)

    return use


# ---------------------------------------------------------------------------
# Reading the card
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "capability, too_old",
    [(PASCAL, True), ((5, 2), True), (VOLTA, True), (TURING, False), (AMPERE, False), (BLACKWELL, False), (None, False)],
)
def test_only_cards_older_than_gtx16_rtx20_are_too_old(capability, too_old):
    assert cuda_card.card_too_old(capability) is too_old


@pytest.mark.parametrize("text, expected", [("6.1", (6, 1)), (" 12.0\n", (12, 0)), ("", None), ("n/a", None)])
def test_capability_text_from_nvidia_smi(text, expected):
    assert cuda_card.parse_capability(text) == expected


def test_capability_comes_from_the_driver_first(monkeypatch):
    monkeypatch.setattr(cuda_card, "_CACHE", {})
    monkeypatch.setattr(cuda_card, "_from_driver", lambda: PASCAL)
    monkeypatch.setattr(cuda_card, "_from_nvidia_smi", lambda: pytest.fail("driver answer must win"))
    assert cuda_card.compute_capability() == PASCAL


def test_driver_without_a_usable_card_means_no_card(monkeypatch):
    """A card hidden from the runtimes (CUDA_VISIBLE_DEVICES) must not be
    found again through nvidia-smi, which ignores that setting."""
    monkeypatch.setattr(cuda_card, "_CACHE", {})
    monkeypatch.setattr(cuda_card, "_from_driver", lambda: cuda_card._NO_DEVICE)
    monkeypatch.setattr(cuda_card, "_from_nvidia_smi", lambda: pytest.fail("nvidia-smi must not be asked"))
    assert cuda_card.compute_capability() is None


def test_nvidia_smi_is_the_fallback_when_the_driver_library_cannot_load(monkeypatch):
    monkeypatch.setattr(cuda_card, "_CACHE", {})
    monkeypatch.setattr(cuda_card, "_from_driver", lambda: None)
    monkeypatch.setattr(cuda_card, "_from_nvidia_smi", lambda: TURING)
    assert cuda_card.compute_capability() == TURING


def test_reason_names_the_card_generation_and_the_processor():
    reason = cuda_card.processor_reason(PASCAL)
    assert "6.1" in reason and "GTX 16 / RTX 20" in reason and "processor" in reason


def test_this_machine_reads_a_capability_without_error():
    """Real driver call (no mocking): a tuple of two numbers or None."""
    cuda_card._CACHE.clear()
    value = cuda_card.compute_capability()
    assert value is None or (len(value) == 2 and all(isinstance(part, int) for part in value))


# ---------------------------------------------------------------------------
# Hardware report
# ---------------------------------------------------------------------------


def _fake_torch(capability):
    class Props:
        major, minor = capability
        total_memory = 8 * 1024**3

    class Cuda:
        @staticmethod
        def is_available():
            return True

        @staticmethod
        def get_device_properties(_index):
            return Props()

        @staticmethod
        def get_device_name(_index):
            return "GeForce GTX 1080" if capability < TURING else "GeForce RTX 3060"

    torch = types.SimpleNamespace(__version__="2.11.0+cu128", cuda=Cuda())
    return torch


def _fake_ort():
    class Session:
        def __init__(self, *args, **kwargs):
            pass

        def get_providers(self):
            return ["CUDAExecutionProvider", "CPUExecutionProvider"]

    return types.SimpleNamespace(
        get_available_providers=lambda: ["CUDAExecutionProvider", "CPUExecutionProvider"],
        SessionOptions=lambda: types.SimpleNamespace(log_severity_level=0),
        InferenceSession=Session,
    )


def _hardware(monkeypatch, capability, probe=None):
    import amv_audio.hardware as hw

    monkeypatch.setitem(sys.modules, "torch", _fake_torch(capability))
    monkeypatch.setitem(sys.modules, "onnxruntime", _fake_ort())
    monkeypatch.setattr(hw, "version", lambda name: "1.29.0")
    monkeypatch.setattr(hw, "_CACHE", {**hw._CACHE, "checked": False})
    if probe is not None:
        monkeypatch.setattr(hw, "_onnx_gpu_active", probe)
    return hw.refresh_hardware(force_cpu=False)


def test_old_card_is_reported_on_the_processor_with_the_reason(monkeypatch):
    info = _hardware(monkeypatch, PASCAL, probe=lambda: pytest.fail("an old card must not even be probed"))

    assert info["onnx_device"] == "cpu"
    assert info["card_too_old"] is True
    assert info["compute_capability"] == "6.1"
    assert info["provider"] == cuda_card.processor_reason(PASCAL)
    # Vocal separation must not pick the FP16 PyTorch model the card cannot run.
    assert info["fp16_capable"] is False


def test_volta_is_old_too_and_loses_the_fp16_model(monkeypatch):
    info = _hardware(monkeypatch, VOLTA, probe=lambda: pytest.fail("an old card must not even be probed"))

    assert info["onnx_device"] == "cpu"
    assert info["fp16_capable"] is False


@pytest.mark.parametrize("capability", [TURING, AMPERE, BLACKWELL])
def test_gtx16_and_newer_use_the_card(monkeypatch, capability):
    info = _hardware(monkeypatch, capability, probe=lambda: True)

    assert info["onnx_device"] == "gpu"
    assert info["provider"] == "CUDAExecutionProvider"
    assert info["card_too_old"] is False
    assert info["fp16_capable"] is True


def test_supported_card_on_the_wrong_runtime_is_told_to_repair(monkeypatch):
    import amv_audio.hardware as hw

    monkeypatch.setattr(hw, "gpu_runtime_needs_repair", lambda: True)
    info = _hardware(monkeypatch, AMPERE, probe=lambda: False)

    assert info["onnx_device"] == "cpu"
    assert "need a repair" in info["provider"]
    assert 'Settings > AI Engine and press "Repair graphics card engine"' in info["onnx_cpu_reason"]
    assert hw.get_dependency_info(force_cpu=False)["gpu_runtime_repair"] is True


def test_right_runtime_that_still_missed_the_card_is_not_sent_to_a_repair_that_changes_nothing(monkeypatch):
    import amv_audio.hardware as hw

    monkeypatch.setattr(hw, "gpu_runtime_needs_repair", lambda: False)
    info = _hardware(monkeypatch, AMPERE, probe=lambda: False)

    assert info["onnx_device"] == "cpu"
    assert info["onnx_cpu_reason"] == hw.UNAVAILABLE_REASON
    assert "Repair" not in info["onnx_cpu_reason"]
    assert hw.get_dependency_info(force_cpu=False)["gpu_runtime_repair"] is False


def test_no_repair_offered_when_the_card_is_used_or_too_old(monkeypatch):
    import amv_audio.hardware as hw

    monkeypatch.setattr(hw, "gpu_runtime_needs_repair", lambda: True)
    _hardware(monkeypatch, AMPERE, probe=lambda: True)
    assert hw.get_dependency_info(force_cpu=False)["gpu_runtime_repair"] is False
    _hardware(monkeypatch, PASCAL, probe=lambda: pytest.fail("an old card must not even be probed"))
    assert hw.get_dependency_info(force_cpu=False)["gpu_runtime_repair"] is False


# ---------------------------------------------------------------------------
# Character Search
# ---------------------------------------------------------------------------


def test_character_search_keeps_an_old_card_on_the_processor_and_says_why(card):
    from amv_charsearch import gpu_runtime

    card(PASCAL)
    gpu_runtime._state.pop("old_card_logged", None)
    assert gpu_runtime.wanted_providers(True, {"CUDAExecutionProvider", "CPUExecutionProvider"}) == [
        "CPUExecutionProvider"
    ]

    class Ort:
        def get_available_providers(self):
            return ["CUDAExecutionProvider", "CPUExecutionProvider"]

        def SessionOptions(self):
            return types.SimpleNamespace(log_severity_level=0)

        def InferenceSession(self, path, sess_options=None, providers=None):
            assert providers == ["CPUExecutionProvider"]
            return types.SimpleNamespace(get_providers=lambda: ["CPUExecutionProvider"])

    logs = []
    session = gpu_runtime.create_session("m.onnx", True, log=logs.append, ort=Ort())
    assert gpu_runtime.session_device(session.get_providers()) == "cpu"
    assert any("6.1" in line and "processor" in line for line in logs)
    gpu_runtime._state.pop("old_card_logged", None)


@pytest.mark.parametrize("capability", [TURING, BLACKWELL])
def test_character_search_uses_gtx16_and_newer(card, capability):
    from amv_charsearch import gpu_runtime

    card(capability)
    wanted = gpu_runtime.wanted_providers(True, {"CUDAExecutionProvider", "CPUExecutionProvider"})
    assert wanted[0][0] == "CUDAExecutionProvider"


# ---------------------------------------------------------------------------
# BG Remover
# ---------------------------------------------------------------------------


def _fake_rembg(monkeypatch):
    calls = []
    module = types.ModuleType("rembg")
    module.new_session = lambda model_name, providers: calls.append(providers) or "session"
    monkeypatch.setitem(sys.modules, "rembg", module)
    return calls


def test_bg_remover_keeps_an_old_card_on_the_processor(monkeypatch, card):
    from amv_bgremove.models import create_session, cuda_fallback_message

    card(PASCAL)
    calls = _fake_rembg(monkeypatch)
    create_session("anime", force_cpu=False)
    assert calls == [["CPUExecutionProvider"]]

    session = types.SimpleNamespace(inner_session=types.SimpleNamespace(get_providers=lambda: ["CPUExecutionProvider"]))
    assert cuda_fallback_message(session, force_cpu=False) == cuda_card.processor_reason(PASCAL)


def test_bg_remover_asks_for_the_card_on_gtx16_and_newer(monkeypatch, card):
    from amv_bgremove.models import create_session

    card(TURING)
    calls = _fake_rembg(monkeypatch)
    create_session("anime", force_cpu=False)
    assert calls == [["CUDAExecutionProvider", "CPUExecutionProvider"]]


@pytest.mark.parametrize(
    "hardware, has_cuda, note",
    [
        ({"onnx_device": "gpu"}, True, None),
        ({"onnx_device": "cpu", "onnx_cpu_reason": "The graphics card files need a repair."}, False,
         "The graphics card files need a repair."),
        ({"onnx_device": "cpu"}, False, None),  # no NVIDIA card: the page's own text
    ],
)
def test_bg_remover_page_gets_the_reason_for_the_processor(monkeypatch, hardware, has_cuda, note):
    import bgremove_cli

    sent = []
    monkeypatch.setattr(bgremove_cli, "get_hw_info", lambda: dict(hardware))
    monkeypatch.setattr(bgremove_cli, "get_dependency_info", lambda: {"onnxruntime": True})
    monkeypatch.setattr(bgremove_cli, "emit", sent.append)

    bgremove_cli.status()

    assert sent[0]["hardware"]["hasCuda"] is has_cuda
    assert sent[0]["hardware"]["gpuNote"] == note


# ---------------------------------------------------------------------------
# Setup does not push the runtime download onto old cards
# ---------------------------------------------------------------------------


def test_setup_leaves_an_old_cards_runtime_alone(card):
    card(PASCAL)
    assert installer_mod.gpu_runtime_acceptable({"version": "1.31.1", "cuda": "13.0"}) is True
    assert installer_mod.gpu_runtime_acceptable(None) is False


def test_setup_still_replaces_the_wrong_runtime_on_supported_cards(card):
    card(TURING)
    assert installer_mod.gpu_runtime_acceptable({"version": "1.31.1", "cuda": "13.0"}) is False
    assert installer_mod.gpu_runtime_acceptable({"version": "1.29.0", "cuda": "12.8"}) is True


# ---------------------------------------------------------------------------
# Vocal separation on an old card runs entirely on the processor
# ---------------------------------------------------------------------------


def test_separation_on_an_old_card_is_moved_to_the_processor():
    from amv_audio.separator import _device_label, _keep_on_processor

    separator = types.SimpleNamespace(
        torch_device="cuda",
        torch_device_cpu="cpu",
        onnx_execution_provider=["CUDAExecutionProvider"],
        model_instance=types.SimpleNamespace(uses_pytorch_inference=False),
    )
    _keep_on_processor(separator)

    assert separator.torch_device == "cpu"
    assert separator.onnx_execution_provider == ["CPUExecutionProvider"]
    assert _device_label(separator, {"fp16": False}, {"onnx_device": "cpu"}) == "CPU"


# ---------------------------------------------------------------------------
# Stem names
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    ["Kim_Vocal_2", "model_bs_roformer_ep_317_sdr_12.9755"],
)
def test_each_stem_keeps_its_own_name_and_nothing_is_overwritten(tmp_path, model):
    from amv_audio.separator import _process_output_files

    song = tmp_path / "My Song (TV Size).wav"
    song.write_bytes(b"original")
    vocals = tmp_path / f"My Song (TV Size)_(Vocals)_{model}.wav"
    instrumental = tmp_path / f"My Song (TV Size)_(Instrumental)_{model}.wav"
    vocals.write_bytes(b"vocals")
    instrumental.write_bytes(b"instrumental")

    outputs, _backup = _process_output_files(
        [str(instrumental), str(vocals)], song, tmp_path, False, True, 0, "wav"
    )

    by_name = {Path(path).name: Path(path).read_bytes() for path in outputs}
    assert by_name == {
        "My Song (TV Size) [instrumental].wav": b"instrumental",
        "My Song (TV Size) [vocals].wav": b"vocals",
    }


@pytest.mark.parametrize(
    "file_name, label",
    [
        ("a_(Vocals)_Kim_Vocal_2.wav", "vocals"),
        ("a_(Instrumental)_Kim_Vocal_2.wav", "instrumental"),
        ("a (live)_(No Vocals)_some_model.wav", "instrumental"),
        ("a_(Drums)_htdemucs.wav", "drums"),
        ("a_(Other)_htdemucs.flac", "other"),
    ],
)
def test_stem_label_comes_from_the_stem_part_of_the_name(file_name, label):
    from amv_audio.separator import _stem_label

    assert _stem_label(file_name) == label


def test_two_stems_with_the_same_label_are_both_kept(tmp_path):
    from amv_audio.separator import _process_output_files

    song = tmp_path / "x.wav"
    song.write_bytes(b"original")
    first = tmp_path / "x_(Vocals)_m1.wav"
    second = tmp_path / "x_(Vocals)_m2.wav"
    first.write_bytes(b"1")
    second.write_bytes(b"2")

    outputs, _backup = _process_output_files([str(first), str(second)], song, tmp_path, False, True, 0, "wav")

    assert len(set(outputs)) == 2
    assert sorted(Path(path).read_bytes() for path in outputs) == [b"1", b"2"]
