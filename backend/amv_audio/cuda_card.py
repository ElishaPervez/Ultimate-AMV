"""Which NVIDIA card is present, by its real compute capability, and whether
the ONNX features may use it.

Character Search, BG Remover and vocal separation run their models in the
ONNX runtime. The pinned GPU runtime (CUDA 12, see runtime_versions) and the
app's CUDA PyTorch only carry complete code for GTX 16 / RTX 20 (Turing,
compute capability 7.5) and newer. Older cards (GTX 10 and before, Volta)
stay on the processor for these features, as they did before the pin.

The capability is read from the NVIDIA driver itself (nvcuda.dll), which
needs no PyTorch import and honours CUDA_VISIBLE_DEVICES like the runtimes
do; nvidia-smi is the fallback when the driver library cannot be loaded.
Device 0 is the one the ONNX runtime uses by default.
"""

import ctypes
import subprocess
import sys

# GTX 16 and RTX 20 (Turing) are compute capability 7.5.
MIN_ONNX_GPU_CAPABILITY = (7, 5)

_NO_DEVICE = "no-device"
_CACHE = {}

_ATTRIBUTE_MAJOR = 75  # CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR
_ATTRIBUTE_MINOR = 76  # CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR


def _from_driver():
    """(major, minor), _NO_DEVICE when the driver has no usable card, or
    None when the driver library cannot be loaded at all."""
    try:
        lib = ctypes.WinDLL("nvcuda.dll") if sys.platform == "win32" else ctypes.CDLL("libcuda.so.1")
    except OSError:
        return None
    try:
        if lib.cuInit(0) != 0:
            return _NO_DEVICE
        device = ctypes.c_int()
        if lib.cuDeviceGet(ctypes.byref(device), 0) != 0:
            return _NO_DEVICE
        major, minor = ctypes.c_int(), ctypes.c_int()
        if lib.cuDeviceGetAttribute(ctypes.byref(major), _ATTRIBUTE_MAJOR, device) != 0:
            return _NO_DEVICE
        if lib.cuDeviceGetAttribute(ctypes.byref(minor), _ATTRIBUTE_MINOR, device) != 0:
            return _NO_DEVICE
        return (major.value, minor.value)
    except (OSError, AttributeError):
        return None


def parse_capability(text):
    """"6.1" -> (6, 1); anything else -> None."""
    try:
        major, minor = str(text).strip().split(".")[:2]
        return (int(major), int(minor))
    except (ValueError, TypeError):
        return None


def _from_nvidia_smi():
    try:
        result = subprocess.run(
            ["nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0 or not result.stdout.strip():
        return None
    return parse_capability(result.stdout.strip().splitlines()[0])


def compute_capability():
    """(major, minor) of the card the runtimes use, or None when there is no
    NVIDIA card or it cannot be read. Read once per process."""
    if "value" not in _CACHE:
        found = _from_driver()
        if found is None:
            found = _from_nvidia_smi()
        _CACHE["value"] = None if found == _NO_DEVICE else found
    return _CACHE["value"]


def card_too_old(capability):
    """True only for a known card older than GTX 16 / RTX 20. Unknown is not
    "too old": the ONNX session then reports what it really got."""
    return capability is not None and tuple(capability) < MIN_ONNX_GPU_CAPABILITY


def processor_reason(capability):
    """Plain sentence for why an old card runs these features on the processor."""
    major, minor = capability
    return (
        f"This graphics card (compute capability {major}.{minor}) is older than the GTX 16 / RTX 20 series, "
        "so Character Search, BG Remover and vocal separation run on the processor."
    )
