"""The GPU ONNX runtime is locked to one exact CUDA 12 build.

Why: the unpinned upgrade installed onnxruntime-gpu 1.31.1, a CUDA 13 build.
The only NVIDIA libraries in the app's Python are CUDA PyTorch's CUDA 12 ones,
so that build lists the GPU as available and then runs character search, BG
Remover and vocal separation on the processor. Existing GPU users have it, so
setup must recognise it as wrong and replace it; CPU users must be untouched.

Uses pytest's monkeypatch only (pytest-mock is not in the bundled Python).
"""

import re
import sys
from pathlib import Path

import pytest

_BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))

from amv_audio import cuda_card  # noqa: E402
from amv_audio import gpu as gpu_mod  # noqa: E402
from amv_audio import installer as installer_mod  # noqa: E402
from amv_audio import runtime_versions as pins  # noqa: E402
from amv_audio import setup as setup_mod  # noqa: E402

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def supported_card(monkeypatch):
    """An RTX 50 card (compute capability 12.0) unless a test says otherwise,
    so results do not depend on the machine running the tests."""
    monkeypatch.setattr(cuda_card, "compute_capability", lambda: (12, 0))

LOCKED = {"version": "1.29.0", "cuda": "12.8"}
PYPI_LATEST_CUDA13 = {"version": "1.31.1", "cuda": "13.0"}
# PyPI's own 1.29.0 has the same version number as the locked build but is
# compiled for CUDA 13: the case a version pin alone cannot catch.
PYPI_SAME_VERSION_CUDA13 = {"version": "1.29.0", "cuda": "13.0"}


# ---------------------------------------------------------------------------
# The pin itself
# ---------------------------------------------------------------------------


def test_pin_names_the_cuda12_wheel_for_the_bundled_python_by_url_and_hash():
    assert pins.ONNXRUNTIME_GPU_VERSION == "1.29.0"
    assert pins.ONNXRUNTIME_GPU_CUDA_MAJOR == "12"
    assert pins.ONNXRUNTIME_GPU_WHEEL_URL.startswith("https://aiinfra.pkgs.visualstudio.com/")
    assert pins.ONNXRUNTIME_GPU_WHEEL_URL.endswith("/onnxruntime_gpu-1.29.0-cp313-cp313-win_amd64.whl")
    assert re.fullmatch(r"[0-9a-f]{64}", pins.ONNXRUNTIME_GPU_WHEEL_SHA256)
    assert pins.ONNXRUNTIME_GPU_PACKAGE == (
        f"onnxruntime-gpu @ {pins.ONNXRUNTIME_GPU_WHEEL_URL}#sha256={pins.ONNXRUNTIME_GPU_WHEEL_SHA256}"
    )


def test_wheel_matches_the_python_the_release_bundles():
    """The wheel only installs into CPython 3.13. A Python upgrade in the
    release must come with a matching wheel, or GPU setup breaks."""
    workflow = (_ROOT / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
    assert "python-3.13." in workflow
    assert "-cp313-cp313-" in pins.ONNXRUNTIME_GPU_WHEEL_URL


def test_shared_constraints_file_carries_the_gpu_runtime_pin():
    """Every install command passes this file, so even an install that only
    pulls the runtime in as a dependency (audio-separator[gpu], rembg[gpu])
    gets the locked build."""
    body = installer_mod.runtime_constraints_file().read_text(encoding="utf-8")
    assert pins.ONNXRUNTIME_GPU_PACKAGE in body.splitlines()


# ---------------------------------------------------------------------------
# Reading which build is installed
# ---------------------------------------------------------------------------


class _FakeDist:
    def __init__(self, root):
        self.root = root

    def locate_file(self, path):
        return self.root / path


def _fake_install(monkeypatch, tmp_path, version, info_text):
    import importlib.metadata

    if info_text is not None:
        info = tmp_path / "onnxruntime" / "capi" / "build_and_package_info.py"
        info.parent.mkdir(parents=True)
        info.write_text(info_text, encoding="utf-8")
    monkeypatch.setattr(installer_mod, "recorded_version", lambda name: version if name == "onnxruntime-gpu" else None)
    monkeypatch.setattr(importlib.metadata, "distribution", lambda name: _FakeDist(tmp_path))


def test_build_reads_cuda_version_from_the_installed_files(monkeypatch, tmp_path):
    _fake_install(
        monkeypatch,
        tmp_path,
        "1.29.0",
        "package_name = 'onnxruntime-gpu'\n__version__ = '1.29.0'\ncuda_version = '12.8'\n",
    )
    assert installer_mod.gpu_runtime_build() == {"version": "1.29.0", "cuda": "12.8"}


def test_build_with_the_cuda13_info_file_is_reported_as_cuda13(monkeypatch, tmp_path):
    _fake_install(
        monkeypatch,
        tmp_path,
        "1.31.1",
        'package_name = "onnxruntime-gpu"\n__version__ = "1.31.1"\ncuda_version = "13.0"\n',
    )
    assert installer_mod.gpu_runtime_build() == {"version": "1.31.1", "cuda": "13.0"}


def test_build_without_info_file_has_unknown_cuda(monkeypatch, tmp_path):
    """A CPU build that overwrote the files leaves no CUDA version behind."""
    _fake_install(monkeypatch, tmp_path, "1.29.0", None)
    build = installer_mod.gpu_runtime_build()
    assert build == {"version": "1.29.0", "cuda": None}
    assert installer_mod.is_locked_gpu_runtime(build) is False


def test_build_is_none_when_the_gpu_runtime_is_not_installed(monkeypatch):
    monkeypatch.setattr(installer_mod, "recorded_version", lambda name: None)
    assert installer_mod.gpu_runtime_build() is None


@pytest.mark.parametrize(
    "build, locked",
    [
        (LOCKED, True),
        ({"version": "1.29.0", "cuda": "12.4"}, True),
        (PYPI_LATEST_CUDA13, False),
        (PYPI_SAME_VERSION_CUDA13, False),
        ({"version": "1.28.0", "cuda": "12.8"}, False),
        ({"version": "1.29.0", "cuda": None}, False),
        ({"version": "1.29.0", "cuda": "120"}, False),
        (None, False),
    ],
)
def test_only_the_exact_cuda12_build_counts_as_locked(build, locked):
    assert installer_mod.is_locked_gpu_runtime(build) is locked


# ---------------------------------------------------------------------------
# Setup: existing GPU users are migrated, CPU users are left alone
# ---------------------------------------------------------------------------


def _ready_machine(monkeypatch, *, torch_mode, ort_cpu, gpu_build):
    """Everything else installed and healthy; only the ONNX runtime varies."""
    monkeypatch.setattr(setup_mod, "check_nvidia_gpu", lambda: "RTX 5060 Ti")
    monkeypatch.setattr(
        setup_mod,
        "_installed_torch_mode",
        lambda: (torch_mode, "2.11.0+cu128" if torch_mode == "gpu" else "2.11.0+cpu", torch_mode == "gpu"),
    )
    packages = {
        "audio-separator": True,
        "typing_extensions": True,
        "pydub": True,
        "nelux": True,
        "onnxruntime": ort_cpu,
        "onnxruntime-gpu": gpu_build is not None,
    }
    monkeypatch.setattr(setup_mod, "_check_package", lambda name: packages.get(name, False))
    monkeypatch.setattr(setup_mod, "_missing_audio_runtime_modules", lambda: [])
    monkeypatch.setattr(setup_mod, "_nelux_importable", lambda: True)
    monkeypatch.setattr(setup_mod, "_numeric_runtime_ready", lambda: True)
    monkeypatch.setattr(installer_mod, "gpu_runtime_build", lambda: gpu_build)
    # Build commands in the pip form so the test does not depend on uv
    # being downloaded on the machine running it.
    monkeypatch.setattr(installer_mod, "active_installer", lambda: "pip")


def _runtime_steps(plan):
    return [cmd for cmd in plan["installs"] if any(part.startswith("onnxruntime-gpu @ ") for part in cmd)]


@pytest.mark.parametrize("wrong_build", [PYPI_LATEST_CUDA13, PYPI_SAME_VERSION_CUDA13])
def test_gpu_user_on_a_cuda13_build_gets_the_locked_build_installed(monkeypatch, wrong_build):
    _ready_machine(monkeypatch, torch_mode="gpu", ort_cpu=False, gpu_build=wrong_build)

    plan = setup_mod.collect_setup_plan("gpu")

    assert plan["success_mode"] is None, "a wrong build must not count as ready"
    assert any("CUDA 12" in issue and "processor" in issue for issue in plan["issues"])
    steps = _runtime_steps(plan)
    assert len(steps) == 1
    step = steps[0]
    assert pins.ONNXRUNTIME_GPU_PACKAGE in step
    # Forced: a same-version CUDA 13 build would otherwise be "already satisfied".
    assert "--force-reinstall" in step
    # Only the runtime is replaced; the rest of the stack is healthy.
    assert not any("audio-separator[gpu]" in " ".join(cmd) for cmd in plan["installs"])
    status = {row["component"]: row["status"] for row in plan["rows"]}
    assert status["GPU Runtime"].startswith("Wrong build")


def test_gpu_user_on_a_cuda13_build_is_replaced_even_when_the_stack_reinstalls(monkeypatch):
    _ready_machine(monkeypatch, torch_mode="gpu", ort_cpu=False, gpu_build=PYPI_SAME_VERSION_CUDA13)
    monkeypatch.setattr(setup_mod, "_missing_audio_runtime_modules", lambda: ["librosa"])

    plan = setup_mod.collect_setup_plan("gpu")

    assert len(_runtime_steps(plan)) == 1
    assert any("audio-separator[gpu]" in " ".join(cmd) for cmd in plan["installs"])


def test_gpu_user_on_the_locked_build_needs_nothing(monkeypatch):
    _ready_machine(monkeypatch, torch_mode="gpu", ort_cpu=False, gpu_build=LOCKED)

    plan = setup_mod.collect_setup_plan("gpu")

    assert plan["installs"] == []
    assert plan["issues"] == []
    assert plan["success_mode"] == "gpu"
    status = {row["component"]: row["status"] for row in plan["rows"]}
    assert status["GPU Runtime"] == "Installed (1.29.0, CUDA 12.8)"


def test_gpu_user_without_any_runtime_gets_the_locked_build(monkeypatch):
    _ready_machine(monkeypatch, torch_mode="gpu", ort_cpu=False, gpu_build=None)

    plan = setup_mod.collect_setup_plan("gpu")

    assert len(_runtime_steps(plan)) == 1
    assert "Install GPU ONNX Runtime" in plan["issues"]


def test_cpu_user_is_unaffected(monkeypatch):
    """A healthy CPU setup stays ready, and its commands never ask for the
    GPU wheel (the constraints file only applies to packages an install
    wants, and CPU installs want plain onnxruntime)."""
    _ready_machine(monkeypatch, torch_mode="cpu", ort_cpu=True, gpu_build=None)
    # The GPU build check must not even be consulted for a CPU plan.
    monkeypatch.setattr(
        installer_mod,
        "gpu_runtime_build",
        lambda: pytest.fail("CPU setup must not inspect the GPU runtime build"),
    )

    plan = setup_mod.collect_setup_plan("cpu")

    assert plan["installs"] == []
    assert plan["success_mode"] == "cpu"
    for cmd in gpu_mod.get_cpu_switch_cmds():
        assert not any(part.startswith("onnxruntime-gpu @ ") for part in cmd)


def test_gpu_runtime_step_names_the_exact_wheel():
    cmd = gpu_mod.get_gpu_runtime_install_cmd()
    assert pins.ONNXRUNTIME_GPU_PACKAGE in cmd
    assert "-c" in cmd


def test_pip_fallback_keeps_the_exact_wheel(monkeypatch, tmp_path):
    """When uv fails, the step is retried through pip; the URL and hash must
    survive that rewrite as one argument."""
    uv = tmp_path / installer_mod._UV_EXE
    uv.write_bytes(b"")
    monkeypatch.setattr(installer_mod, "_tools_dir", lambda: tmp_path)
    monkeypatch.setattr(installer_mod, "uv_available", lambda refresh=False: True)

    uv_cmd = gpu_mod.get_gpu_runtime_install_cmd()
    assert installer_mod.is_uv_cmd(uv_cmd)
    assert "--reinstall-package" in uv_cmd
    pip_cmd = installer_mod.to_pip_cmd(uv_cmd)
    assert pins.ONNXRUNTIME_GPU_PACKAGE in pip_cmd
    assert "--force-reinstall" in pip_cmd


# ---------------------------------------------------------------------------
# The hardware report states the provider an ONNX session really got
# ---------------------------------------------------------------------------


class _FakeProps:
    major, minor, total_memory = 12, 0, 8 * 1024**3


class _FakeCuda:
    @staticmethod
    def is_available():
        return True

    @staticmethod
    def get_device_properties(_index):
        return _FakeProps()

    @staticmethod
    def get_device_name(_index):
        return "RTX 5060 Ti"


class _FakeTorch:
    __version__ = "2.11.0+cu128"
    cuda = _FakeCuda()


def _fake_ort(session_providers):
    class _Options:
        log_severity_level = 0

    class _Session:
        def __init__(self, model, sess_options=None, providers=None):
            self.model = model

        def get_providers(self):
            return list(session_providers)

    class _Ort:
        SessionOptions = _Options
        InferenceSession = _Session

        @staticmethod
        def get_available_providers():
            # Both builds claim the GPU; only the session tells the truth.
            return ["CUDAExecutionProvider", "CPUExecutionProvider"]

    return _Ort()


@pytest.mark.parametrize(
    "session_providers, provider, device",
    [
        (["CUDAExecutionProvider", "CPUExecutionProvider"], "CUDAExecutionProvider", "gpu"),
        (["CPUExecutionProvider"], "The graphics card files need a repair", "cpu"),
    ],
)
def test_hardware_report_states_the_real_onnx_provider(monkeypatch, session_providers, provider, device):
    import amv_audio.hardware as hw

    monkeypatch.setitem(sys.modules, "torch", _FakeTorch())
    monkeypatch.setitem(sys.modules, "onnxruntime", _fake_ort(session_providers))
    monkeypatch.setattr(hw, "version", lambda name: "1.29.0")
    monkeypatch.setattr(hw, "_CACHE", {**hw._CACHE, "checked": False})
    monkeypatch.setattr(hw, "gpu_runtime_needs_repair", lambda: True)

    info = hw.refresh_hardware(force_cpu=False)

    assert info["provider"].startswith(provider)
    assert info["onnx_device"] == device
    assert info["device_short"] == "CUDA"  # PyTorch still sees the card either way


class _Obj:
    def __init__(self, **values):
        self.__dict__.update(values)


@pytest.mark.parametrize(
    "separator, settings, hw, label",
    [
        # Kim Vocal 2 (ONNX session) on a card the runtime can really use.
        (_Obj(model_instance=_Obj(uses_pytorch_inference=False), onnx_execution_provider=["CUDAExecutionProvider"]),
         {"fp16": False}, {"onnx_device": "gpu"}, "CUDA"),
        # Same, but the runtime cannot use the card: it runs on the processor.
        (_Obj(model_instance=_Obj(uses_pytorch_inference=False), onnx_execution_provider=["CUDAExecutionProvider"]),
         {"fp16": False}, {"onnx_device": "cpu"}, "CPU"),
        (_Obj(model_instance=_Obj(uses_pytorch_inference=False), onnx_execution_provider=["CPUExecutionProvider"]),
         {"fp16": False}, {"onnx_device": "gpu"}, "CPU"),
        # BS-Roformer (PyTorch) follows PyTorch's device.
        (_Obj(model_instance=_Obj(), torch_device="cuda"), {"fp16": True}, {"onnx_device": "cpu"}, "CUDA (FP16)"),
        (_Obj(model_instance=_Obj(), torch_device="cpu"), {"fp16": True}, {"onnx_device": "gpu"}, "CPU"),
    ],
)
def test_separation_progress_names_the_device_the_model_really_runs_on(separator, settings, hw, label):
    from amv_audio.separator import _device_label

    assert _device_label(separator, settings, hw) == label


def test_probe_model_is_a_real_onnx_model():
    """The embedded model must be loadable by the installed runtime."""
    ort = pytest.importorskip("onnxruntime")
    import amv_audio.hardware as hw

    session = ort.InferenceSession(hw._PROBE_MODEL, providers=["CPUExecutionProvider"])
    import numpy as np

    out = session.run(None, {"x": np.array([[-1.0, 0.0, 2.0, -3.0]], dtype=np.float32)})[0]
    assert out.tolist() == [[0.0, 0.0, 2.0, 0.0]]


# ---------------------------------------------------------------------------
# audioread: audio-separator imports it, librosa 1.0 no longer brings it
# ---------------------------------------------------------------------------


def test_audio_setup_installs_and_checks_audioread():
    from amv_audio import dependencies as deps_mod

    assert "audioread" in gpu_mod.AUDIO_RUNTIME_PACKAGES
    assert ("audioread", "audioread") in deps_mod.AUDIO_RUNTIME_MODULES
    assert deps_mod.KNOWN_MODULE_PACKAGES["audioread"] == "audioread"
    for commands in (gpu_mod.get_gpu_switch_cmds(), gpu_mod.get_cpu_switch_cmds()):
        assert any("audioread" in command for command in commands)


# ---------------------------------------------------------------------------
# Dependency repair (BG Remover's GPU path) uses the same check
# ---------------------------------------------------------------------------


def test_repair_treats_a_cuda13_build_as_not_ready(monkeypatch):
    from amv_audio import dependencies as deps_mod

    monkeypatch.setattr(deps_mod, "_package_exists", lambda name: name == "onnxruntime-gpu")
    monkeypatch.setattr(installer_mod, "gpu_runtime_build", lambda: PYPI_LATEST_CUDA13)
    monkeypatch.setattr(deps_mod, "_ort_cuda_probe", lambda: pytest.fail("the provider probe trusts a CUDA 13 build"))

    assert deps_mod._runtime_ready(True) is False


def _job_with_wrong_build(monkeypatch, install_error):
    """A BG Remover GPU job on a machine that still has the CUDA 13 build."""
    from amv_audio import dependencies as deps_mod

    state = {"build": PYPI_LATEST_CUDA13}
    monkeypatch.setattr(installer_mod, "gpu_runtime_build", lambda: state["build"])
    monkeypatch.setattr(deps_mod, "_module_exists", lambda name: True)
    monkeypatch.setattr(deps_mod, "_package_exists", lambda name: name == "onnxruntime-gpu")
    monkeypatch.setattr(deps_mod, "_ort_cuda_probe", lambda: True)
    monkeypatch.setattr(deps_mod, "_ort_still_imports", lambda: True)
    monkeypatch.setattr(deps_mod, "add_log", lambda *args, **kwargs: None)
    # No app session unless a test sets one: nothing is remembered on disk.
    monkeypatch.delenv(deps_mod.APP_SESSION_ENV, raising=False)
    state["downloads"] = 0

    def fake_install(gpu, progress_callback=None):
        state["downloads"] += 1
        if install_error:
            raise RuntimeError(install_error)
        state["build"] = LOCKED

    monkeypatch.setattr(deps_mod, "_install_runtime", fake_install)
    return deps_mod, state


def test_job_replaces_a_cuda13_build_before_running(monkeypatch):
    deps_mod, state = _job_with_wrong_build(monkeypatch, None)

    assert deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True) is True
    assert state["build"] == LOCKED


def test_job_still_runs_when_the_replacement_cannot_be_downloaded(monkeypatch):
    """Offline, or the user pressed "Skip for now": the job must run on the
    build it has (the processor), as before the pin, not fail."""
    deps_mod, state = _job_with_wrong_build(monkeypatch, "network unreachable")
    messages = []

    deps_mod.ensure_feature_dependencies(
        "bgremove_gpu", gpu=True, progress_callback=lambda stage, percent, message: messages.append(message)
    )

    assert state["build"] == PYPI_LATEST_CUDA13
    assert any("runs on the processor" in message for message in messages)


def test_job_still_fails_when_no_runtime_is_left(monkeypatch):
    deps_mod, state = _job_with_wrong_build(monkeypatch, "disk full")
    monkeypatch.setattr(installer_mod, "gpu_runtime_build", lambda: None)

    with pytest.raises(RuntimeError):
        deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True)


def test_job_fails_clearly_when_the_failed_replacement_left_a_runtime_that_no_longer_imports(monkeypatch):
    """Removing the processor twin first can take the shared runtime files
    with it while the GPU build's record stays. If the download then fails,
    the job must stop with the dependency error, not start and crash later."""
    deps_mod, state = _job_with_wrong_build(monkeypatch, "network unreachable")
    monkeypatch.setattr(deps_mod, "_ort_still_imports", lambda: False)

    with pytest.raises(RuntimeError, match="network unreachable"):
        deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True)


def _in_app_session(monkeypatch, tmp_path, deps_mod, session):
    monkeypatch.setenv(deps_mod.APP_SESSION_ENV, session)
    monkeypatch.setattr(deps_mod, "_download_failure_file", lambda: tmp_path / "gpu-runtime-download-failed.json")


def test_after_one_failed_download_later_jobs_of_the_session_go_straight_to_the_processor(monkeypatch, tmp_path):
    deps_mod, state = _job_with_wrong_build(monkeypatch, "network unreachable")
    _in_app_session(monkeypatch, tmp_path, deps_mod, "app-run-1")

    deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True)
    messages = []
    deps_mod.ensure_feature_dependencies(
        "bgremove_gpu", gpu=True,
        progress_callback=lambda stage, percent, message: messages.append(message),
    )

    assert state["downloads"] == 1
    assert state["build"] == PYPI_LATEST_CUDA13
    assert any("runs on the processor" in message for message in messages)


def test_the_next_app_launch_tries_the_download_again(monkeypatch, tmp_path):
    deps_mod, state = _job_with_wrong_build(monkeypatch, "network unreachable")
    _in_app_session(monkeypatch, tmp_path, deps_mod, "app-run-1")
    deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True)

    monkeypatch.setenv(deps_mod.APP_SESSION_ENV, "app-run-2")
    deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True)

    assert state["downloads"] == 2


def test_a_remembered_failure_is_not_trusted_when_the_runtime_no_longer_loads(monkeypatch, tmp_path):
    deps_mod, state = _job_with_wrong_build(monkeypatch, "network unreachable")
    _in_app_session(monkeypatch, tmp_path, deps_mod, "app-run-1")
    deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True)
    monkeypatch.setattr(deps_mod, "_ort_still_imports", lambda: False)

    with pytest.raises(RuntimeError, match="network unreachable"):
        deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True)
    assert state["downloads"] == 2


def test_without_an_app_session_every_run_tries_the_download(monkeypatch):
    deps_mod, state = _job_with_wrong_build(monkeypatch, "network unreachable")

    deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True)
    deps_mod.ensure_feature_dependencies("bgremove_gpu", gpu=True)

    assert state["downloads"] == 2


def test_repair_installs_the_exact_wheel(monkeypatch):
    from amv_audio import dependencies as deps_mod

    commands = []
    monkeypatch.setattr(deps_mod, "_package_exists", lambda name: False)
    monkeypatch.setattr(deps_mod, "_run_prepared_install", lambda cmd, progress_callback=None: commands.append(cmd))
    monkeypatch.setattr(installer_mod, "active_installer", lambda: "pip")

    deps_mod._install_runtime(gpu=True)
    deps_mod._install_runtime(gpu=False)

    assert pins.ONNXRUNTIME_GPU_PACKAGE in commands[0]
    assert "onnxruntime" in commands[1]
    assert not any(part.startswith("onnxruntime-gpu") for part in commands[1])
