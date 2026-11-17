"""Which onnxruntime build and which NVIDIA libraries character search uses,
and proof of what actually ran.

The normal route (what users get): GPU setup installs onnxruntime-gpu
1.29.0 built for CUDA 12 (pinned in amv_audio/runtime_versions.py), and the
only NVIDIA libraries in the app's Python are PyTorch's CUDA 12 ones. This
module puts PyTorch's library folder on the search path before onnxruntime
loads, so its CUDA provider finds them. Measured November 2026 on an RTX
5060 Ti: CCIP 16 ms vs 208 ms on the processor, head detector 14 ms vs 88 ms.

History: until 2026-11-18 the GPU setup installed the newest onnxruntime-gpu
(1.31.1, built for CUDA 13; its CUDA provider needs cublas64_13.dll). That
provider failed to load against PyTorch's CUDA 12 libraries and onnxruntime
quietly ran everything on the processor.

Development option: a separate "GPU runtime folder" holding its own NVIDIA
libraries (the NVIDIA pip wheels, installed with --target), optionally with
its own onnxruntime package. It is found from, in order:
  1. the ULTIMATE_AMV_CHARSEARCH_GPU_RUNTIME environment variable;
  2. <tools dir>/charsearch-gpu.
Nothing in the app's shared Python is changed. Without such a folder the
normal route above is used.

Whatever is requested, callers report the provider a session ACTUALLY got
(session_device), never the one they asked for.
"""

import os
import sys
from pathlib import Path

RUNTIME_ENV = "ULTIMATE_AMV_CHARSEARCH_GPU_RUNTIME"
RUNTIME_FOLDER_NAME = "charsearch-gpu"
CUDA = "CUDAExecutionProvider"
CPU = "CPUExecutionProvider"

# Loaded by absolute path before onnxruntime, so these exact files serve the
# CUDA provider even if a same-named DLL (PyTorch's cudnn64_9.dll for CUDA 12)
# sits elsewhere on the search path. Order matters: dependencies first.
PRELOAD_PATTERNS = ("cudart64_*.dll", "cublasLt64_*.dll", "cublas64_*.dll", "nvrtc64_*.dll", "cudnn64_*.dll")

# CUDA provider settings, measured 2026-11-14 on an RTX 5060 Ti:
# - use_tf32 off: TF32 made the models about 20% faster on their own but
#   moved CCIP scores by up to 0.0004, and a whole-episode search is limited
#   by reading stills (software decode), not by the GPU, so it saved nothing.
#   With it off, GPU scores match the processor's to about 0.000001.
# - HEURISTIC algorithm choice: as fast as EXHAUSTIVE here, without a slow
#   search for every new batch shape.
CUDA_OPTIONS = {
    "cudnn_conv_algo_search": "HEURISTIC",
    "use_tf32": "0",
}

GPU_SESSION_THREADS = 2  # processor threads per GPU session (the few steps the GPU provider leaves to the CPU)

_state = {"prepared": None}


def runtime_folder():
    """The GPU runtime folder, or None when there is none."""
    configured = os.environ.get(RUNTIME_ENV, "").strip()
    if configured:
        path = Path(configured).expanduser()
        return path.resolve() if path.is_dir() else None
    from .detector import tools_dir

    path = tools_dir() / RUNTIME_FOLDER_NAME
    return path.resolve() if path.is_dir() else None


def _dll_dirs(folder):
    dirs = sorted({str(path.parent) for path in Path(folder).rglob("*.dll")
                   if "onnxruntime" not in path.parts})
    return dirs


def _preload(dirs, log):
    """Load the NVIDIA libraries by full path. Returns the files loaded."""
    import ctypes

    loaded = []
    for pattern in PRELOAD_PATTERNS:
        for folder in dirs:
            for path in sorted(Path(folder).glob(pattern)):
                try:
                    ctypes.WinDLL(str(path))
                    loaded.append(str(path))
                except OSError as error:
                    log(f"GPU runtime: could not load {path.name}: {error}")
    return loaded


def _torch_lib_dir():
    """PyTorch's lib folder (its CUDA 12 libraries) without importing torch:
    importing it would load every DLL in that folder, including a CUDA 12
    cudnn64_9.dll that would shadow a CUDA 13 one."""
    import importlib.util

    spec = importlib.util.find_spec("torch")
    if spec is None or not spec.origin:
        return None
    lib = os.path.join(os.path.dirname(spec.origin), "lib")
    return lib if os.path.isdir(lib) else None


def prepare(use_gpu, log=lambda message: None):
    """Set up where onnxruntime and the NVIDIA libraries come from. Call
    before the first `import onnxruntime`; later calls return the first
    result. Returns a dict describing what was set up."""
    if _state["prepared"] is not None:
        return _state["prepared"]
    info = {"folder": None, "onnxruntimeFromFolder": False, "dllDirs": [], "preloaded": [], "route": "app"}
    folder = runtime_folder()
    if folder is not None:
        info["folder"] = str(folder)
        if (folder / "onnxruntime" / "__init__.py").is_file():
            if "onnxruntime" in sys.modules:
                log("GPU runtime: onnxruntime was already imported, so the runtime folder's own build is not used.")
            else:
                sys.path.insert(0, str(folder))
                info["onnxruntimeFromFolder"] = True
    elif os.environ.get(RUNTIME_ENV, "").strip():
        log(f"GPU runtime: {RUNTIME_ENV} points at a folder that does not exist; using the app's onnxruntime.")
    if use_gpu and sys.platform == "win32":
        dirs = _dll_dirs(folder) if folder is not None else []
        if dirs:
            info["route"] = "runtime-folder"
        else:
            # No NVIDIA libraries of its own: PyTorch's CUDA 12 ones, which
            # only serve an onnxruntime built for CUDA 12.
            lib = _torch_lib_dir()
            dirs = [lib] if lib else []
            info["route"] = "torch-cuda12" if lib else "app"
        for path in dirs:
            try:
                os.add_dll_directory(path)
            except OSError:
                pass
            if path not in os.environ.get("PATH", ""):
                os.environ["PATH"] = path + os.pathsep + os.environ.get("PATH", "")
        info["dllDirs"] = dirs
        if info["route"] == "runtime-folder":
            info["preloaded"] = _preload(dirs, log)
    _state["prepared"] = info
    return info


def import_onnxruntime(use_gpu, log=lambda message: None):
    prepare(use_gpu, log)
    import onnxruntime

    return onnxruntime


def card_too_old():
    """True when the graphics card is older than GTX 16 / RTX 20 (by its real
    compute capability): the GPU runtime has no complete code for it, so
    character search stays on the processor there (amv_audio/cuda_card.py)."""
    from amv_audio.cuda_card import card_too_old as too_old, compute_capability

    return too_old(compute_capability())


def wanted_providers(use_gpu, available):
    """Providers to ask for, in order, from what this onnxruntime build has."""
    if use_gpu and CUDA in available and not card_too_old():
        return [(CUDA, dict(CUDA_OPTIONS)), CPU]
    return [CPU]


def session_device(providers):
    """'gpu' only when the session really got the CUDA provider."""
    return "gpu" if CUDA in (providers or []) else "cpu"


def create_session(model_file, use_gpu, log=lambda message: None, ort=None):
    """An onnxruntime session on the GPU when asked and possible, else on the
    processor. A CUDA provider that fails to load (missing or mismatched
    NVIDIA libraries) leaves only the processor provider in the session; that
    session is rebuilt with the processor's thread settings. A CUDA session
    that raises is retried on the processor."""
    ort = ort or import_onnxruntime(use_gpu, log)
    providers = wanted_providers(use_gpu, set(ort.get_available_providers()))
    if use_gpu and providers == [CPU] and card_too_old() and not _state.get("old_card_logged"):
        from amv_audio.cuda_card import compute_capability, processor_reason

        _state["old_card_logged"] = True
        log(processor_reason(compute_capability()))
    try:
        session = ort.InferenceSession(str(model_file), sess_options=session_options(ort, providers != [CPU]),
                                       providers=providers)
    except Exception as error:  # noqa: BLE001 - a broken GPU setup must not stop a CPU run
        if providers == [CPU]:
            raise
        log(f"GPU session failed ({type(error).__name__}: {error}); using the processor.")
        return ort.InferenceSession(str(model_file), sess_options=session_options(ort, False), providers=[CPU])
    if providers != [CPU] and session_device(session.get_providers()) != "gpu":
        # The CUDA provider did not load (for example the old CUDA 13 build
        # next to PyTorch's CUDA 12 libraries) and onnxruntime quietly gave
        # the session the processor. The session still has the small GPU
        # thread pool, which makes a processor run several times slower, so
        # it is rebuilt with the processor's defaults.
        log("GPU provider did not load; using the processor.")
        session = ort.InferenceSession(str(model_file), sess_options=session_options(ort, False), providers=[CPU])
    return session


def session_options(ort, gpu):
    """Processor sessions keep onnxruntime's defaults (all cores). GPU
    sessions get a small, non-spinning processor thread pool: by default
    every session keeps one busy-waiting thread per core, and two GPU
    sessions doing that starved the video decoders and picture preparation
    (measured 2026-11-14: processor 92% busy, GPU only 44%)."""
    options = ort.SessionOptions()
    options.log_severity_level = 3
    if gpu:
        options.intra_op_num_threads = GPU_SESSION_THREADS
        options.inter_op_num_threads = 1
        options.add_session_config_entry("session.intra_op.allow_spinning", "0")
        options.add_session_config_entry("session.inter_op.allow_spinning", "0")
    return options


def loaded_gpu_libraries():
    """Full paths of the NVIDIA and onnxruntime GPU libraries loaded in this
    process (Windows only; [] elsewhere). Proof of which files served a run."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    psapi = ctypes.WinDLL("psapi")
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = wintypes.HANDLE
    psapi.EnumProcessModules.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    psapi.GetModuleFileNameExW.argtypes = [wintypes.HANDLE, wintypes.HMODULE, wintypes.LPWSTR, wintypes.DWORD]
    process = kernel.GetCurrentProcess()
    modules = (wintypes.HMODULE * 2048)()
    needed = wintypes.DWORD()
    if not psapi.EnumProcessModules(process, modules, ctypes.sizeof(modules), ctypes.byref(needed)):
        return []
    count = min(len(modules), needed.value // ctypes.sizeof(wintypes.HMODULE))
    keys = ("cudart", "cublas", "cudnn", "nvrtc", "onnxruntime_providers_cuda", "nvinfer")
    found = []
    buffer = ctypes.create_unicode_buffer(1024)
    for index in range(count):
        if psapi.GetModuleFileNameExW(process, modules[index], buffer, 1024):
            name = os.path.basename(buffer.value).lower()
            if any(key in name for key in keys):
                found.append(buffer.value)
    return sorted(found)
