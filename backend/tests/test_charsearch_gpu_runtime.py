"""Character search on the GPU: where onnxruntime and the NVIDIA libraries come
from, which providers are asked for, and that every model reports the device
it REALLY ran on, falling back to the processor when the GPU is unusable.

No GPU and no real model needed: onnxruntime is replaced by a small fake
whose sessions get whichever providers a test decides.
"""

import os
import sys
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

BACKEND = Path(__file__).resolve().parents[1]
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from amv_charsearch import detector as detector_mod, gpu_runtime  # noqa: E402
from amv_charsearch.matchers import ccip  # noqa: E402
from amv_charsearch.matchers.base import ClipView, CutoutView, FrameView, MatcherContext  # noqa: E402

CUDA, CPU = gpu_runtime.CUDA, gpu_runtime.CPU


class FakeOptions:
    def __init__(self):
        self.config = {}
        self.intra_op_num_threads = 0
        self.inter_op_num_threads = 0
        self.log_severity_level = 2

    def add_session_config_entry(self, key, value):
        self.config[key] = value


class FakeSession:
    def __init__(self, providers, output=None):
        self._providers = providers
        self.output = output
        self.batches = []

    def get_providers(self):
        return list(self._providers)

    def run(self, names, feeds):
        data = next(iter(feeds.values()))
        self.batches.append(len(data))
        return [self.output(data)]


class FakeOrt:
    """available: what get_available_providers() lists. gets: the providers a
    session really ends up with (a CUDA provider whose libraries fail to load
    leaves only the CPU one). fail_gpu: a GPU session raises instead."""

    SessionOptions = FakeOptions

    def __init__(self, available, gets=None, fail_gpu=False):
        self.available = available
        self.gets = gets
        self.fail_gpu = fail_gpu
        self.calls = []

    def get_available_providers(self):
        return list(self.available)

    def InferenceSession(self, path, sess_options=None, providers=None):
        names = [p[0] if isinstance(p, tuple) else p for p in providers]
        self.calls.append({"providers": providers, "options": sess_options})
        if CUDA in names and self.fail_gpu:
            raise RuntimeError("CUDA failure 35: driver too old")
        return FakeSession(self.gets if (self.gets is not None and CUDA in names) else names)


@pytest.fixture(autouse=True)
def fresh_state(monkeypatch):
    monkeypatch.setattr(gpu_runtime, "_state", {"prepared": None, "room": None, "job": "scan"})
    # A supported card with plenty of room unless a test says otherwise, so
    # these tests do not depend on the graphics card of the machine running them.
    monkeypatch.setattr(gpu_runtime, "card_too_old", lambda: False)
    monkeypatch.setattr(gpu_runtime, "card_memory", lambda: (16000.0, 16384.0))
    monkeypatch.delenv(gpu_runtime.RUNTIME_ENV, raising=False)


# -- provider choice ------------------------------------------------------------

def test_gpu_asks_for_cuda_first_with_options_then_cpu():
    wanted = gpu_runtime.wanted_providers(True, {CUDA, CPU})
    assert wanted[0][0] == CUDA and wanted[0][1]["use_tf32"] == "0" and wanted[1] == CPU


def test_cpu_or_no_cuda_build_asks_only_for_cpu():
    assert gpu_runtime.wanted_providers(False, {CUDA, CPU}) == [CPU]
    assert gpu_runtime.wanted_providers(True, {CPU}) == [CPU]


def test_device_comes_from_the_providers_the_session_got():
    assert gpu_runtime.session_device([CUDA, CPU]) == "gpu"
    assert gpu_runtime.session_device([CPU]) == "cpu"
    assert gpu_runtime.session_device([]) == "cpu"
    assert gpu_runtime.session_device(None) == "cpu"


def test_gpu_session_gets_a_small_quiet_thread_pool_and_cpu_session_keeps_defaults():
    ort = FakeOrt([CUDA, CPU])
    gpu_runtime.create_session("m.onnx", True, ort=ort)
    gpu_runtime.create_session("m.onnx", False, ort=ort)
    gpu_opts, cpu_opts = ort.calls[0]["options"], ort.calls[1]["options"]
    assert gpu_opts.intra_op_num_threads == gpu_runtime.GPU_SESSION_THREADS
    assert gpu_opts.config["session.intra_op.allow_spinning"] == "0"
    assert cpu_opts.intra_op_num_threads == 0 and cpu_opts.config == {}
    assert ort.calls[1]["providers"] == [CPU]


def test_cuda_that_fails_to_load_is_reported_as_cpu():
    """onnxruntime drops a CUDA provider whose libraries are missing and says
    nothing; the session's own provider list is the only truth."""
    ort = FakeOrt([CUDA, CPU], gets=[CPU])
    session = gpu_runtime.create_session("m.onnx", True, ort=ort)
    assert gpu_runtime.session_device(session.get_providers()) == "cpu"


def test_cuda_that_silently_drops_gets_the_full_processor_thread_pool():
    """A CUDA build that cannot load its libraries (the old CUDA 13 runtime)
    hands back a processor-only session without raising. That session must not
    keep the 2-thread GPU settings: it is rebuilt with the processor defaults."""
    ort, logs = FakeOrt([CUDA, CPU], gets=[CPU]), []
    session = gpu_runtime.create_session("m.onnx", True, log=logs.append, ort=ort)
    assert session.get_providers() == [CPU]
    assert ort.calls[-1]["providers"] == [CPU]
    final = ort.calls[-1]["options"]
    assert final.intra_op_num_threads == 0 and final.config == {}
    assert any("using the processor" in line for line in logs)


def test_gpu_session_that_got_cuda_is_not_rebuilt():
    ort = FakeOrt([CUDA, CPU])
    gpu_runtime.create_session("m.onnx", True, ort=ort)
    assert len(ort.calls) == 1


def test_gpu_session_that_raises_is_retried_on_the_cpu():
    ort, logs = FakeOrt([CUDA, CPU], fail_gpu=True), []
    session = gpu_runtime.create_session("m.onnx", True, log=logs.append, ort=ort)
    assert session.get_providers() == [CPU]
    assert ort.calls[-1]["providers"] == [CPU]
    assert any("using the processor" in line for line in logs)


def test_cpu_session_errors_are_not_hidden():
    class Broken(FakeOrt):
        def InferenceSession(self, *args, **kwargs):
            raise RuntimeError("model file is damaged")

    with pytest.raises(RuntimeError, match="damaged"):
        gpu_runtime.create_session("m.onnx", False, ort=Broken([CPU]))


# -- where the runtime comes from ----------------------------------------------

def _runtime_folder(root, with_ort=True, with_dlls=True):
    if with_ort:
        (root / "onnxruntime").mkdir(parents=True)
        (root / "onnxruntime" / "__init__.py").write_text("")
    if with_dlls:
        (root / "nvidia" / "cu13" / "bin").mkdir(parents=True)
        (root / "nvidia" / "cu13" / "bin" / "cublas64_13.dll").write_bytes(b"")
    return root


@pytest.fixture
def sandbox(monkeypatch):
    """prepare() edits sys.path, PATH and the DLL search list: keep it all local."""
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setenv("PATH", os.environ.get("PATH", ""))
    monkeypatch.setattr(sys, "platform", "win32")
    added = []
    monkeypatch.setattr(os, "add_dll_directory", lambda path: added.append(path), raising=False)
    monkeypatch.setattr(gpu_runtime, "_preload", lambda dirs, log: [f"{d}/preloaded" for d in dirs])
    monkeypatch.delitem(sys.modules, "onnxruntime", raising=False)
    return added


def test_runtime_folder_from_the_environment_variable(tmp_path, monkeypatch):
    monkeypatch.setenv(gpu_runtime.RUNTIME_ENV, str(tmp_path))
    assert gpu_runtime.runtime_folder() == tmp_path.resolve()
    monkeypatch.setenv(gpu_runtime.RUNTIME_ENV, str(tmp_path / "missing"))
    assert gpu_runtime.runtime_folder() is None


def test_runtime_folder_from_the_tools_folder(tmp_path, monkeypatch):
    monkeypatch.setenv("ULTIMATE_AMV_TOOLS_DIR", str(tmp_path))
    assert gpu_runtime.runtime_folder() is None
    (tmp_path / gpu_runtime.RUNTIME_FOLDER_NAME).mkdir()
    assert gpu_runtime.runtime_folder() == (tmp_path / gpu_runtime.RUNTIME_FOLDER_NAME).resolve()


def test_prepare_uses_the_folders_onnxruntime_and_nvidia_libraries(tmp_path, monkeypatch, sandbox):
    folder = _runtime_folder(tmp_path / "rt")
    monkeypatch.setenv(gpu_runtime.RUNTIME_ENV, str(folder))
    info = gpu_runtime.prepare(True)
    bin_dir = str((folder / "nvidia" / "cu13" / "bin").resolve())
    assert info["route"] == "runtime-folder" and info["onnxruntimeFromFolder"]
    assert sys.path[0] == str(folder.resolve())
    assert sandbox == [bin_dir] and os.environ["PATH"].startswith(bin_dir)
    assert info["preloaded"] == [f"{bin_dir}/preloaded"]
    assert gpu_runtime.prepare(False) is info  # once per process


def test_prepare_for_the_cpu_loads_no_nvidia_libraries(tmp_path, monkeypatch, sandbox):
    monkeypatch.setenv(gpu_runtime.RUNTIME_ENV, str(_runtime_folder(tmp_path / "rt")))
    info = gpu_runtime.prepare(False)
    assert info["dllDirs"] == [] and info["preloaded"] == [] and sandbox == []
    assert info["onnxruntimeFromFolder"]  # same onnxruntime build on both devices


def test_folder_without_nvidia_libraries_falls_back_to_pytorchs(tmp_path, monkeypatch, sandbox):
    monkeypatch.setenv(gpu_runtime.RUNTIME_ENV, str(_runtime_folder(tmp_path / "rt", with_dlls=False)))
    monkeypatch.setattr(gpu_runtime, "_torch_lib_dir", lambda: str(tmp_path / "torch_lib"))
    info = gpu_runtime.prepare(True)
    assert info["route"] == "torch-cuda12" and sandbox == [str(tmp_path / "torch_lib")]
    assert info["preloaded"] == []


def test_no_folder_and_no_pytorch_leaves_the_app_runtime(monkeypatch, sandbox, tmp_path):
    monkeypatch.setenv("ULTIMATE_AMV_TOOLS_DIR", str(tmp_path))
    monkeypatch.setattr(gpu_runtime, "_torch_lib_dir", lambda: None)
    info = gpu_runtime.prepare(True)
    assert info["route"] == "app" and info["folder"] is None and sandbox == []


def test_a_missing_folder_is_said_out_loud(tmp_path, monkeypatch, sandbox):
    monkeypatch.setenv(gpu_runtime.RUNTIME_ENV, str(tmp_path / "nope"))
    monkeypatch.setattr(gpu_runtime, "_torch_lib_dir", lambda: None)
    logs = []
    gpu_runtime.prepare(True, log=logs.append)
    assert any("does not exist" in line for line in logs)


# -- the models report what they really ran on ----------------------------------

def _yolo_output(data):
    """One box per image, centred, 100 x 100 at 640, class score 0.9."""
    out = np.zeros((len(data), 5, 3), dtype=np.float32)
    out[:, :, 0] = [320, 320, 100, 100, 0.9]
    return out


def _detector(monkeypatch, providers):
    session = FakeSession(providers, output=_yolo_output)

    class Meta:
        custom_metadata_map = {"imgsz": "[640, 640]", "names": "{0: 'head'}"}

    session.get_modelmeta = lambda: Meta()
    monkeypatch.setattr(gpu_runtime, "create_session", lambda *args, **kwargs: session)
    return detector_mod.Detector(detector_mod.DETECTORS["head"], "model.onnx", use_gpu=True), session


def test_detector_on_the_gpu_batches_frames(monkeypatch):
    detector, session = _detector(monkeypatch, [CUDA, CPU])
    assert detector.device == "gpu" and detector.batch_size == detector_mod.GPU_BATCH
    images = [Image.new("RGB", (1280, 720)) for _ in range(detector_mod.GPU_BATCH + 3)]
    found = detector.detect_prepared([detector.prepare_input(i) for i in images], [i.size for i in images])
    assert session.batches == [detector_mod.GPU_BATCH, 3]
    assert len(found) == len(images) and all(result[0][0] == [540, 304, 740, 416] for result in found)


def test_detector_whose_gpu_failed_reports_cpu_and_runs_one_frame_at_a_time(monkeypatch):
    detector, session = _detector(monkeypatch, [CPU])
    assert detector.device == "cpu" and detector.batch_size == detector_mod.CPU_BATCH
    images = [Image.new("RGB", (1280, 720)) for _ in range(3)]
    batched = detector.detect_prepared([detector.prepare_input(i) for i in images], [i.size for i in images])
    assert session.batches == [1, 1, 1]
    assert batched == [detector.detect(image) for image in images]  # same answer either way


def _ccip(monkeypatch, providers, device="gpu"):
    session = FakeSession(providers, output=lambda data: np.ones((len(data), ccip.FEATURE_SIZE), np.float32))
    monkeypatch.setattr(gpu_runtime, "create_session", lambda *args, **kwargs: session)
    monkeypatch.setattr(detector_mod, "ensure_model", lambda spec, root=None: Path("model_feat.onnx"))
    logs = []
    matcher = ccip.CcipMatcher({}, MatcherContext(device=device, log=logs.append))
    return matcher, session, logs


def test_ccip_on_the_gpu_uses_the_gpu_batch(monkeypatch):
    matcher, session, logs = _ccip(monkeypatch, [CUDA, CPU])
    rows = matcher.features([Image.new("RGB", (64, 64)) for _ in range(10)])
    assert matcher.device == "gpu" and rows.shape == (10, ccip.FEATURE_SIZE)
    assert session.batches == [2, 2, 2, 2, 2] and ccip.GPU_FEATURE_BATCH == 2
    assert not any("could not use CUDA" in line for line in logs)
    matcher.close()


def test_ccip_whose_gpu_failed_says_so_and_keeps_the_cpu_batch(monkeypatch):
    matcher, session, logs = _ccip(monkeypatch, [CPU])
    matcher.features([Image.new("RGB", (64, 64)) for _ in range(10)])
    assert matcher.device == "cpu" and session.batches == [8, 2]
    assert any("could not use CUDA" in line for line in logs)
    matcher.close()


class FailingGpuSession(FakeSession):
    """A graphics card session whose calls fail (out of graphics memory)."""

    def run(self, names, feeds):
        raise RuntimeError("CUDA failure 2: out of memory")


def test_graphics_card_calls_take_turns(monkeypatch):
    import threading
    import time

    inside, most = [0], [0]
    lock = threading.Lock()

    class Slow(FakeSession):
        def run(self, names, feeds):
            with lock:
                inside[0] += 1
                most[0] = max(most[0], inside[0])
            time.sleep(0.02)
            with lock:
                inside[0] -= 1
            return [np.zeros(1)]

    gpu, cpu = Slow([CUDA, CPU]), Slow([CPU])
    threads = [threading.Thread(target=lambda s=s: [gpu_runtime.run(s, ["o"], {"x": np.zeros(1)}) for _ in range(5)])
               for s in (gpu, gpu, gpu)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert most[0] == 1  # never two graphics card calls at once
    with gpu_runtime.RUN_LOCK:  # processor calls need no turn
        gpu_runtime.run(cpu, ["o"], {"x": np.zeros(1)})


def test_detector_whose_gpu_call_fails_finishes_on_the_processor(monkeypatch):
    failing = FailingGpuSession([CUDA, CPU])
    working = FakeSession([CPU], output=_yolo_output)

    class Meta:
        custom_metadata_map = {"imgsz": "[640, 640]", "names": "{0: 'head'}"}

    failing.get_modelmeta = working.get_modelmeta = lambda: Meta()
    asked = []
    monkeypatch.setattr(gpu_runtime, "create_session",
                        lambda path, use_gpu, **kwargs: asked.append(use_gpu) or (failing if use_gpu else working))
    logs = []
    detector = detector_mod.Detector(detector_mod.DETECTORS["head"], "model.onnx", use_gpu=True, log=logs.append)
    assert detector.device == "gpu"
    images = [Image.new("RGB", (1280, 720)) for _ in range(detector_mod.GPU_BATCH + 2)]
    found = detector.detect_prepared([detector.prepare_input(i) for i in images], [i.size for i in images])
    assert len(found) == len(images) and all(result[0][0] == [540, 304, 740, 416] for result in found)
    assert asked == [True, False] and detector.device == "cpu" and detector.batch_size == detector_mod.CPU_BATCH
    assert working.batches == [1] * len(images)  # the failed call redone one frame at a time, then the rest
    assert any("continues on the processor" in line for line in logs)


def test_ccip_whose_gpu_call_fails_finishes_on_the_processor(monkeypatch):
    failing = FailingGpuSession([CUDA, CPU])
    working = FakeSession([CPU], output=lambda data: np.ones((len(data), ccip.FEATURE_SIZE), np.float32))
    monkeypatch.setattr(gpu_runtime, "create_session", lambda path, use_gpu, **kwargs: failing if use_gpu else working)
    monkeypatch.setattr(detector_mod, "ensure_model", lambda spec, root=None: Path("model_feat.onnx"))
    logs = []
    matcher = ccip.CcipMatcher({}, MatcherContext(device="gpu", log=logs.append))
    rows = matcher.features([Image.new("RGB", (64, 64)) for _ in range(5)])
    assert rows.shape == (5, ccip.FEATURE_SIZE) and matcher.device == "cpu"
    assert sum(working.batches) == 5
    assert any("continues on the processor" in line for line in logs)
    matcher.close()


def test_ccip_crops_every_cutout_from_one_decoded_still(monkeypatch):
    matcher, _session, _logs = _ccip(monkeypatch, [CPU], device="cpu")
    loads = []
    still = Image.new("RGB", (200, 100), (10, 20, 30))

    def load():
        loads.append(1)
        return still

    frame = FrameView(0, 1.0, 200, 100, load=load)
    cutouts = [CutoutView(0, n, "head", 0.9, [0, 0, 50, 50], [n * 10, 0, n * 10 + 50, 50], load=None) for n in range(3)]
    seen = []
    monkeypatch.setattr(matcher, "features", lambda images: seen.extend(images) or np.zeros((len(images), 768), np.float32))
    matcher.describe_many([ClipView("k", "c", 0.0, 2.0, [frame], cutouts)])
    assert len(loads) == 1 and [image.size for image in seen] == [(50, 50)] * 3
    matcher.close()


# -- room on the card -----------------------------------------------------------
# Windows moves graphics memory that does not fit into system memory instead
# of failing, so a job checks the card's free memory before its first model.

def _card_with(monkeypatch, free_mb, total_mb=4096.0):
    reads = []

    def memory():
        reads.append(1)
        return None if free_mb is None else (float(free_mb), float(total_mb))

    monkeypatch.setattr(gpu_runtime, "card_memory", memory)
    return reads


def test_a_card_without_room_puts_every_model_of_the_job_on_the_processor(monkeypatch):
    reads = _card_with(monkeypatch, 1500)
    ort, logs = FakeOrt([CUDA, CPU]), []
    first = gpu_runtime.create_session("head.onnx", True, log=logs.append, ort=ort)
    second = gpu_runtime.create_session("ccip.onnx", True, log=logs.append, ort=ort)
    assert first.get_providers() == [CPU] and second.get_providers() == [CPU]
    assert all(call["providers"] == [CPU] for call in ort.calls)
    # Read once, before anything of the job is on the card; said once, plainly.
    assert len(reads) == 1
    said = [line for line in logs if "runs on the processor" in line]
    assert len(said) == 1 and "1.5 GB free of 4.0 GB" in said[0]


def test_a_card_with_room_gets_capped_model_sessions(monkeypatch):
    _card_with(monkeypatch, 3500)
    ort = FakeOrt([CUDA, CPU])
    session = gpu_runtime.create_session("head.onnx", True, ort=ort, cap_mb=1200)
    assert gpu_runtime.session_device(session.get_providers()) == "gpu"
    cuda_options = ort.calls[0]["providers"][0][1]
    assert cuda_options["gpu_mem_limit"] == str(1200 * 2 ** 20)
    assert cuda_options["use_tf32"] == "0"  # the measured settings stay


def test_unknown_free_memory_does_not_block_the_card(monkeypatch):
    _card_with(monkeypatch, None)
    session = gpu_runtime.create_session("head.onnx", True, ort=FakeOrt([CUDA, CPU]))
    assert gpu_runtime.session_device(session.get_providers()) == "gpu"
    assert gpu_runtime.card_room()["models"] is True


def test_the_face_check_needs_less_room_than_a_scan(monkeypatch):
    free = gpu_runtime.JOB_NEEDS_MB["faces"] + gpu_runtime.MARGIN_MB + 100
    assert free < gpu_runtime.JOB_NEEDS_MB["scan"] + gpu_runtime.MARGIN_MB
    _card_with(monkeypatch, free)
    gpu_runtime.set_job("faces")
    session = gpu_runtime.create_session("face.onnx", True, ort=FakeOrt([CUDA, CPU]))
    assert gpu_runtime.session_device(session.get_providers()) == "gpu"


def test_a_processor_job_never_reads_the_card(monkeypatch):
    reads = _card_with(monkeypatch, 100)
    gpu_runtime.create_session("head.onnx", False, ort=FakeOrt([CUDA, CPU]))
    assert reads == []


def test_stills_decoders_go_on_the_card_only_when_they_fit_next_to_the_models(monkeypatch):
    models = gpu_runtime.JOB_NEEDS_MB["scan"] + gpu_runtime.MARGIN_MB
    _card_with(monkeypatch, models + 2 * gpu_runtime.DECODER_MB)
    logs = []
    assert gpu_runtime.decoders_fit(2, logs.append) is True
    assert gpu_runtime.decoders_fit(4, logs.append) is False
    assert gpu_runtime.decoders_fit(4, logs.append) is False
    assert len([line for line in logs if "decoded on the processor" in line]) == 1


def test_no_room_for_the_models_means_no_stills_decoders_on_the_card(monkeypatch):
    _card_with(monkeypatch, 500)
    assert gpu_runtime.decoders_fit(1) is False
