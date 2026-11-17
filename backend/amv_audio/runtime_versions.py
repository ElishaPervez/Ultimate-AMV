"""Pinned native runtime versions that must be upgraded as tested sets."""

NUMPY_VERSION = "2.4.4"
NUMPY_PACKAGE = f"numpy=={NUMPY_VERSION}"
NUMBA_VERSION = "0.65.1"
NUMBA_PACKAGE = f"numba=={NUMBA_VERSION}"

TORCH_VERSION = "2.11.0"
TORCH_PACKAGES = [
    f"torch=={TORCH_VERSION}",
    "torchvision==0.26.0",
    f"torchaudio=={TORCH_VERSION}",
]

# The GPU ONNX runtime (character search, BG Remover, vocal separation) must
# be built for CUDA 12: the only NVIDIA libraries in the app's Python are the
# CUDA 12 ones that ship inside CUDA PyTorch (cu128). A CUDA 13 build lists
# the CUDA provider as available, fails to load it, and silently runs every
# model on the processor. That is what the unpinned 1.31.1 did.
#
# PyPI's onnxruntime-gpu 1.29.0 IS a CUDA 13 build. The CUDA 12 build with the
# same version number only exists on Microsoft's own "onnxruntime-cuda-12"
# package feed, so a version pin alone cannot tell the two apart. The exact
# wheel is named by URL and checked by SHA-256 instead, and the installed one
# is identified by the CUDA version recorded inside it (see
# installer.gpu_runtime_build). 1.29.0 is the last release on that feed.
#
# The wheel is for CPython 3.13 on 64-bit Windows, the app's bundled Python.
# A Python upgrade must swap this wheel too (test_runtime_pins checks it).
ONNXRUNTIME_GPU_VERSION = "1.29.0"
ONNXRUNTIME_GPU_CUDA_MAJOR = "12"
ONNXRUNTIME_GPU_WHEEL_URL = (
    "https://aiinfra.pkgs.visualstudio.com/2692857e-05ef-43b4-ba9c-ccf1c22c437c"
    "/_packaging/9387c3aa-d9ad-4513-968c-383f6f7f53b8/pypi/download/onnxruntime-gpu/1.29"
    "/onnxruntime_gpu-1.29.0-cp313-cp313-win_amd64.whl"
)
ONNXRUNTIME_GPU_WHEEL_SHA256 = "7a293c0cb4c336f4586f6db6f59ad20b647565aea433a7cffdb397c32cd34fbc"
ONNXRUNTIME_GPU_PACKAGE = (
    f"onnxruntime-gpu @ {ONNXRUNTIME_GPU_WHEEL_URL}#sha256={ONNXRUNTIME_GPU_WHEEL_SHA256}"
)

# Nelux wheels link against a specific PyTorch minor version. Nelux 0.11.0 is
# the Windows CPython 3.13 build verified against PyTorch 2.11 and the exact
# NVDEC reader options used by clip_cli.py.
NELUX_PACKAGE = "nelux==0.11.0"
