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
import threading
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
# - kSameAsRequested (measured 2026-11-18): each session's memory pool grows
#   by what a call needs instead of doubling. The head finder alone went from
#   2.2 GB to 1.7 GB at 16 stills a call, at the same speed.
CUDA_OPTIONS = {
    "cudnn_conv_algo_search": "HEURISTIC",
    "use_tf32": "0",
    "arena_extend_strategy": "kSameAsRequested",
}

GPU_SESSION_THREADS = 2  # processor threads per GPU session (the few steps the GPU provider leaves to the CPU)

# Model calls on the graphics card take turns. Measured 2026-11-18 on an RTX
# 5060 Ti over one episode's stills: the head finder and CCIP running at the
# same time on two threads took 79 s and 80 s of model time (65 and 56 ms per
# picture); taking turns, 16 s and 21 s (13 and 14 ms per picture), and the
# whole step went from 94 s to 41 s with identical results.
RUN_LOCK = threading.Lock()

_state = {"prepared": None, "room": None, "job": "scan"}
_room_lock = threading.Lock()

# -- room on the card ---------------------------------------------------------
# Windows never refuses graphics memory that does not fit: it quietly moves
# the overflow into system memory, and the models then run several times
# slower while the whole desktop stutters. So before a job puts its first
# model on the card, the card's free memory is read once (NVIDIA's management
# library, which sees every program's use of the card), and the job takes the
# graphics card route only when its models fit with a margin. Otherwise every
# model of that job runs on the processor and the log says why.
#
# What each job's models hold on the card at most, plus room for the picture
# decoders when stills are decoded on the card (frames.py). Measured
# 2026-12-05 on an RTX 5060 Ti as the process's dedicated graphics memory in
# full runs of a 25 minute 1080p episode: scan 1338 MB (head finder and CCIP),
# face check 902 MB. A search runs at most those two scan models.
JOB_NEEDS_MB = {"scan": 1400, "search": 1400, "faces": 950}
# One ffmpeg reader decoding on the card (CUDA context plus picture buffers):
# 296 MB on 1080p 10-bit HEVC, 225 MB on 1080p H.264. Larger pictures take
# more and have not been measured.
DECODER_MB = 300
MARGIN_MB = 300         # left free for the desktop and the other programs
# Per-session caps: a model whose memory pool would grow past this fails its
# call instead of spilling, and the existing fallback moves it to the processor.
# Measured 2026-12-05 on an RTX 5060 Ti at the batch sizes the scan uses: the
# smallest pool the head and face finders run under is 750 MB (9 stills a
# call; 725 fails), CCIP's is 300 MB (2 heads a call; 275 fails). Each cap is
# about one and a half times that: a cap set too low would quietly put the
# model on the processor on every card. With their pool and the CUDA runtime
# the process holds 0.90 GB for a finder alone, 0.55 GB for CCIP alone and
# 1.34 GB for a finder and CCIP together.
SESSION_CAP_MB = {"detector": 1150, "ccip": 500}


def set_job(kind):
    """Which job this process runs ("scan", "search", "faces"); decides how
    much room the card needs. Call before the first model loads."""
    _state["job"] = kind if kind in JOB_NEEDS_MB else "scan"


def _nvml_handle(nvml):
    """NVML handle of the card the CUDA runtimes call device 0 (matched by its
    PCI address: NVML and CUDA may number cards differently), else NVML's 0."""
    import ctypes

    handle = ctypes.c_void_p()
    try:
        cuda = ctypes.WinDLL("nvcuda.dll") if sys.platform == "win32" else ctypes.CDLL("libcuda.so.1")
        device = ctypes.c_int()
        bus = ctypes.create_string_buffer(64)
        if (cuda.cuInit(0) == 0 and cuda.cuDeviceGet(ctypes.byref(device), 0) == 0
                and cuda.cuDeviceGetPCIBusId(bus, 64, device) == 0
                and nvml.nvmlDeviceGetHandleByPciBusId_v2(bus, ctypes.byref(handle)) == 0):
            return handle
    except (OSError, AttributeError):
        pass
    if nvml.nvmlDeviceGetHandleByIndex_v2(0, ctypes.byref(handle)) == 0:
        return handle
    return None


def card_memory():
    """(free MB, total MB) of the card the runtimes use, as the whole card
    stands (every program's use counted), or None when it cannot be read."""
    import ctypes

    class Memory(ctypes.Structure):
        _fields_ = [("total", ctypes.c_ulonglong), ("free", ctypes.c_ulonglong), ("used", ctypes.c_ulonglong)]

    try:
        nvml = ctypes.WinDLL("nvml.dll") if sys.platform == "win32" else ctypes.CDLL("libnvidia-ml.so.1")
    except OSError:
        try:
            nvml = ctypes.WinDLL(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "nvml.dll"))
        except OSError:
            return None
    try:
        if nvml.nvmlInit_v2() != 0:
            return None
        try:
            handle = _nvml_handle(nvml)
            memory = Memory()
            if handle is None or nvml.nvmlDeviceGetMemoryInfo(handle, ctypes.byref(memory)) != 0:
                return None
            return memory.free / 2 ** 20, memory.total / 2 ** 20
        finally:
            nvml.nvmlShutdown()
    except (OSError, AttributeError):
        return None


def card_room(log=lambda message: None):
    """Whether this job's models fit on the card. Read once per process,
    before anything of this job is on the card, so a later model (or the
    stills decoders, decoders_fit) does not count memory an earlier one took.
    Returns {"freeMB", "totalMB", "neededMB", "models": bool}. Unknown free
    memory (no NVIDIA management library) never blocks the card: the
    per-session caps and the processor fallback still apply."""
    with _room_lock:
        if _state.get("room") is not None:
            return _state["room"]
        needed = JOB_NEEDS_MB.get(_state.get("job"), JOB_NEEDS_MB["scan"])
        memory = card_memory()
        room = {"freeMB": None, "totalMB": None, "neededMB": needed, "models": True}
        if memory is not None:
            free, total = memory
            room.update(freeMB=round(free), totalMB=round(total), models=free >= needed + MARGIN_MB)
            if not room["models"]:
                log(f"The graphics card has {free / 1024:.1f} GB free of {total / 1024:.1f} GB and this step needs "
                    f"about {(needed + MARGIN_MB) / 1024:.1f} GB, so it runs on the processor (slower, same results).")
        _state["room"] = room
        return room


def decoders_fit(count, log=lambda message: None):
    """Whether `count` stills decoders also fit on the card next to this
    job's models (the same first reading of free memory as card_room)."""
    room = card_room(log)
    if not room["models"]:
        return False
    if room["freeMB"] is None:
        return True
    fits = room["freeMB"] >= room["neededMB"] + count * DECODER_MB + MARGIN_MB
    if not fits and not _state.get("decoders_logged"):
        _state["decoders_logged"] = True
        log(f"The graphics card has {room['freeMB'] / 1024:.1f} GB free: the models run on it, and the stills "
            "are decoded on the processor to leave them room.")
    return fits


def run(session, output_names, feeds):
    """session.run, one graphics card call at a time across this process (see
    RUN_LOCK). Processor sessions run without waiting."""
    if session_device(session.get_providers()) == "gpu":
        with RUN_LOCK:
            return session.run(output_names, feeds)
    return session.run(output_names, feeds)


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


def create_session(model_file, use_gpu, log=lambda message: None, ort=None, cap_mb=None):
    """An onnxruntime session on the GPU when asked and possible, else on the
    processor. A CUDA provider that fails to load (missing or mismatched
    NVIDIA libraries) leaves only the processor provider in the session; that
    session is rebuilt with the processor's thread settings. A CUDA session
    that raises is retried on the processor. A card without room for this
    job (card_room) gives the processor. cap_mb: the session's graphics
    memory pool never grows past this (a call that would need more fails,
    and the caller moves to the processor)."""
    ort = ort or import_onnxruntime(use_gpu, log)
    providers = wanted_providers(use_gpu, set(ort.get_available_providers()))
    if providers != [CPU] and not card_room(log)["models"]:
        providers = [CPU]
    if providers != [CPU] and cap_mb:
        providers = [(CUDA, dict(CUDA_OPTIONS, gpu_mem_limit=str(int(cap_mb) * 2 ** 20))), CPU]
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
