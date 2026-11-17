import base64
import importlib.util
from importlib.metadata import version

from .config import load_config
from .cuda_card import card_too_old, processor_reason

_CACHE = {
    "checked": False,
    "force_cpu": None,
    "torch_available": False,
    "torch_version": None,
    "ort_available": False,
    "ort_version": None,
    "ort_gpu_active": False,
    "hw_info": None,
}

CUDA_PROVIDER = "CUDAExecutionProvider"
CPU_PROVIDER = "CPUExecutionProvider"

# The Settings > AI Engine button that replaces a wrong graphics card runtime
# (same repair as the startup screen). Kept in step with EngineSettings.tsx.
REPAIR_BUTTON = "Repair graphics card engine"

# Shown when the card is supported but the ONNX runtime cannot use it because
# the installed GPU runtime is not the pinned CUDA 12 build (the old CUDA 13
# one) or is missing. The repair replaces it.
REPAIR_REASON = (
    "The graphics card files need a repair, so Character Search, BG Remover and vocal separation "
    "run on the processor. "
    f"Open Settings > AI Engine and press \"{REPAIR_BUTTON}\"."
)

# Shown when the right runtime is installed but a test session still could not
# use the card (for example its memory was full at that moment). The repair
# would change nothing, so it is not offered.
UNAVAILABLE_REASON = (
    "The graphics card could not be used just now, so Character Search, BG Remover and vocal separation "
    "run on the processor. Close other programs that use the graphics card, or restart the app, then try again."
)


def gpu_runtime_needs_repair():
    """True when the installed GPU ONNX runtime is one the repair replaces:
    not the pinned CUDA 12 build, or none at all. Read from the installed
    files, without importing the runtime."""
    try:
        from . import installer

        return not installer.gpu_runtime_acceptable(installer.gpu_runtime_build())
    except Exception:
        return False

# A one-node ONNX model (Relu on 4 numbers, 75 bytes). Opening a real session
# with it is the only honest answer to "does the ONNX runtime use the
# graphics card": a runtime built for the wrong CUDA version still lists the
# CUDA provider as available, then fails to load it and quietly gives the
# session the processor instead.
_PROBE_MODEL = base64.b64decode(
    "CAcSADo/CgwKAXgSAXkiBFJlbHUSBXByb2JlWhMKAXgSDgoMCAESCAoCCAEKAggEYhMKAXkSDgoMCAESCAoCCAEKAggEQgQKABAN"
)


def _onnx_gpu_active():
    """True only when an ONNX session asked for the GPU really got it.

    Called after PyTorch is imported, which is the same order vocal
    separation and BG Remover load things in: PyTorch brings in the CUDA 12
    libraries the ONNX runtime's GPU provider needs.
    """
    try:
        import onnxruntime as ort

        if CUDA_PROVIDER not in ort.get_available_providers():
            return False
        options = ort.SessionOptions()
        options.log_severity_level = 4
        session = ort.InferenceSession(
            _PROBE_MODEL, sess_options=options, providers=[CUDA_PROVIDER, CPU_PROVIDER]
        )
        return CUDA_PROVIDER in session.get_providers()
    except Exception:
        return False


def _ensure_init(force_cpu=None):
    if _CACHE["checked"] and (
        force_cpu is None or _CACHE["force_cpu"] == bool(force_cpu)
    ):
        return

    if force_cpu is None:
        config = load_config()
        force_cpu = config.get("force_cpu", False)
    force_cpu = bool(force_cpu)
    _CACHE["force_cpu"] = force_cpu

    try:
        import torch

        _CACHE["torch_available"] = True
        _CACHE["torch_version"] = torch.__version__
    except Exception:
        _CACHE["torch_available"] = False
        _CACHE["torch_version"] = None

    try:
        import onnxruntime as ort

        _ = ort.get_available_providers()
        _CACHE["ort_available"] = True
        # The sound runtime loaded, so it is there. Its record can still be
        # unreadable, in which case the panel says "installed" instead of
        # showing a blank where a version belongs. The GPU build is recorded
        # under its own name.
        _CACHE["ort_version"] = "installed"
        for dist_name in ("onnxruntime", "onnxruntime-gpu"):
            try:
                _CACHE["ort_version"] = version(dist_name) or "installed"
                break
            except Exception:
                continue
    except Exception:
        _CACHE["ort_available"] = False
        _CACHE["ort_version"] = None

    gpu_detected = False
    _CACHE["ort_gpu_active"] = False
    if not force_cpu and _CACHE["torch_available"]:
        import torch

        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            gpu_name = torch.cuda.get_device_name(0)
            sm = (props.major, props.minor)
            # Cards older than GTX 16 / RTX 20 keep the ONNX features on the
            # processor (see cuda_card). They also stay off the FP16 PyTorch
            # separation model: the app's CUDA PyTorch has no code for them,
            # so vocal separation uses Kim Vocal 2 on the processor.
            too_old = card_too_old(sm)
            if too_old:
                ort_gpu_active = False
                cpu_reason = processor_reason(sm)
            else:
                # PyTorch seeing the card says nothing about the ONNX runtime
                # (character search, BG Remover, vocal separation). Report
                # the provider an actual ONNX session got.
                ort_gpu_active = _CACHE["ort_available"] and _onnx_gpu_active()
                if ort_gpu_active:
                    cpu_reason = None
                else:
                    cpu_reason = REPAIR_REASON if gpu_runtime_needs_repair() else UNAVAILABLE_REASON
            _CACHE["ort_gpu_active"] = ort_gpu_active
            _CACHE["hw_info"] = {
                "device": gpu_name,
                "device_short": "CUDA",
                "gpu_type": "nvidia",
                "tensor_cores": sm >= (7, 0),
                "fp16_capable": sm >= (7, 0) and not too_old,
                "fp8_capable": sm >= (8, 9),
                "compute_capability": f"{sm[0]}.{sm[1]}",
                "card_too_old": too_old,
                "provider": CUDA_PROVIDER if ort_gpu_active else cpu_reason,
                "onnx_device": "gpu" if ort_gpu_active else "cpu",
                "onnx_cpu_reason": cpu_reason,
                "vram": f"{props.total_memory / (1024**3):.1f} GB",
            }
            gpu_detected = True

    if not gpu_detected:
        from .gpu import check_nvidia_gpu

        nvidia_name = check_nvidia_gpu()
        if nvidia_name:
            msg = "(Forced CPU)" if force_cpu else "(CUDA torch not installed)"
            _CACHE["hw_info"] = {
                "device": f"{nvidia_name} {msg}",
                "device_short": "CPU",
                "gpu_type": "nvidia",
                "tensor_cores": False,
                "fp16_capable": False,
                "fp8_capable": False,
                "provider": "CPU until CUDA torch is installed",
                "onnx_device": "cpu",
                "vram": None,
            }
            gpu_detected = True

    if not gpu_detected:
        _CACHE["hw_info"] = {
            "device": "CPU (Forced)" if force_cpu else "CPU",
            "device_short": "CPU",
            "gpu_type": "cpu",
            "tensor_cores": False,
            "fp16_capable": False,
            "fp8_capable": False,
            "provider": "CPUExecutionProvider" if _CACHE["ort_available"] else "CPU",
            "onnx_device": "cpu",
            "vram": None,
        }

    _CACHE["checked"] = True


def get_hw_info(force_cpu=None):
    _ensure_init() if force_cpu is None else _ensure_init(force_cpu)
    return _CACHE["hw_info"]


def get_dependency_info(force_cpu=None):
    _ensure_init() if force_cpu is None else _ensure_init(force_cpu)
    audio_separator = importlib.util.find_spec("audio_separator") is not None
    pydub = importlib.util.find_spec("pydub") is not None
    typing_extensions = importlib.util.find_spec("typing_extensions") is not None
    cuda_ready = verify_cuda_torch()
    runtime_ready = cuda_ready or _CACHE["ort_available"]
    # Settings offers the graphics card repair only where it helps: a
    # supported NVIDIA card whose GPU runtime is the wrong build or missing.
    hw = _CACHE["hw_info"] or {}
    gpu_runtime_repair = (
        hw.get("gpu_type") == "nvidia"
        and hw.get("onnx_device") != "gpu"
        and not hw.get("card_too_old")
        and gpu_runtime_needs_repair()
    )
    return {
        "gpu_runtime_repair": gpu_runtime_repair,
        "audio_separator": audio_separator,
        "pydub": pydub,
        "typing_extensions": typing_extensions,
        "torch": _CACHE["torch_available"],
        "torch_version": _CACHE["torch_version"],
        "onnxruntime": _CACHE["ort_available"],
        "onnxruntime_version": _CACHE["ort_version"],
        "runtime_ready": runtime_ready,
        "ready": audio_separator and pydub and typing_extensions and runtime_ready,
    }


def get_torch_status(force_cpu=None):
    _ensure_init() if force_cpu is None else _ensure_init(force_cpu)
    return _CACHE["torch_available"], _CACHE["torch_version"]


def verify_cuda_torch():
    try:
        import torch

        return torch.cuda.is_available()
    except Exception:
        return False


def refresh_hardware(force_cpu=None):
    _CACHE["checked"] = False
    _ensure_init() if force_cpu is None else _ensure_init(force_cpu)
    return _CACHE["hw_info"]
