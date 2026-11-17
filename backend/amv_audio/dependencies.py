import importlib.util
import json
import os
import shutil
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from . import installer
from .config import STATE_DIR
from .logs import add_log, append_terminal_log
from .runtime_versions import (
    NELUX_PACKAGE,
    NUMBA_PACKAGE,
    NUMBA_VERSION,
    NUMPY_PACKAGE,
    NUMPY_VERSION,
    ONNXRUNTIME_GPU_PACKAGE,
    TORCH_PACKAGES,
)


FEATURE_REQUIREMENTS = {
    "audio": {
        "modules": [
            ("typing_extensions", "typing_extensions"),
            ("pydub", "pydub"),
            ("audio_separator", "audio-separator"),
        ],
        "packages": [],
    },
    "clip_cpu": {
        "modules": [
            ("typing_extensions", "typing_extensions"),
            ("numpy", NUMPY_PACKAGE),
            # CPU scene detection runs PySceneDetect's ContentDetector, which
            # pulls in cv2 for its HSV frame scoring (0.7 lists opencv-python as
            # a core dep, so no [opencv] extra needed). <0.8 caps the API we
            # drive directly (detector.process_frame).
            ("scenedetect", "scenedetect>=0.6.7,<0.8"),
        ],
        "packages": [],
    },
    "clip_gpu": {
        "modules": [
            ("typing_extensions", "typing_extensions"),
            ("numpy", NUMPY_PACKAGE),
            ("transnetv2_pytorch", "transnetv2-pytorch"),
            ("nelux", NELUX_PACKAGE),
        ],
        "packages": [],
    },
    "bgremove_cpu": {
        "modules": [
            ("typing_extensions", "typing_extensions"),
            ("numpy", NUMPY_PACKAGE),
            # cv2 listed explicitly: processor.py needs it for video decode and
            # rembg >= 2.0.7x no longer depends on opencv itself.
            ("cv2", "opencv-python"),
            ("rembg", "rembg>=2.0.50"),
        ],
        "packages": [],
    },
    "bgremove_gpu": {
        "modules": [
            ("typing_extensions", "typing_extensions"),
            ("numpy", NUMPY_PACKAGE),
            ("cv2", "opencv-python"),
            ("rembg", "rembg[gpu]>=2.0.50"),
        ],
        "packages": [],
    },
    # Character search: the detector runs on whichever onnxruntime flavour is
    # already installed (the BG remover's). A missing runtime is installed by
    # _install_runtime(gpu); there is deliberately no GPU-runtime check here,
    # because that would swap an installed CPU runtime for the GPU one.
    "charsearch": {
        "modules": [
            ("typing_extensions", "typing_extensions"),
            ("numpy", NUMPY_PACKAGE),
            ("PIL", "Pillow"),
            ("onnxruntime", "onnxruntime"),
        ],
        "packages": [],
    },
    "interpolate_cpu": {
        "modules": [
            ("typing_extensions", "typing_extensions"),
            ("numpy", NUMPY_PACKAGE),
            ("torch", "torch"),
            ("torchvision", "torchvision"),
        ],
        "packages": [],
    },
    "interpolate_gpu": {
        "modules": [
            ("typing_extensions", "typing_extensions"),
            ("numpy", NUMPY_PACKAGE),
            ("torch", "torch"),
            ("torchvision", "torchvision"),
        ],
        "packages": [],
    },
}

KNOWN_MODULE_PACKAGES = {
    "audio_separator": "audio-separator",
    "audioop": "audioop-lts",
    "audioread": "audioread",
    "beartype": "beartype>=0.18.5,<0.19.0",
    "cv2": "opencv-python",
    "diffq": "diffq-fixed",
    "einops": "einops",
    "flatbuffers": "flatbuffers",
    "google.protobuf": "protobuf",
    "julius": "julius",
    "librosa": "librosa",
    "ml_collections": "ml_collections",
    "nelux": NELUX_PACKAGE,
    "numba": NUMBA_PACKAGE,
    "numpy": NUMPY_PACKAGE,
    "onnx": "onnx-weekly",
    "onnxruntime": "onnxruntime",
    "packaging": "packaging",
    "PIL": "pillow",
    "pydub": "pydub",
    "rembg": "rembg>=2.0.50",
    "yaml": "pyyaml",
    "requests": "requests",
    "resampy": "resampy",
    "samplerate": "samplerate==0.1.0",
    "scenedetect": "scenedetect>=0.6.7,<0.8",
    "scipy": "scipy",
    "six": "six",
    "soundfile": "soundfile",
    "torch": "torch",
    "torchaudio": "torchaudio",
    "torchvision": "torchvision",
    "tqdm": "tqdm",
    "transnetv2_pytorch": "transnetv2-pytorch",
    "typing_extensions": "typing_extensions",
}

# GPU runtimes need extras-form installs: recent rembg ships onnxruntime only
# behind its extras, so [gpu] is what guarantees onnxruntime-gpu lands with it.
GPU_MODULE_PACKAGES = {
    "rembg": "rembg[gpu]>=2.0.50",
}

AUDIO_RUNTIME_MODULES = [
    ("audioop", "audioop-lts"),
    # Imported by audio-separator, no longer brought in by librosa 1.0 (see
    # AUDIO_RUNTIME_PACKAGES in gpu.py).
    ("audioread", "audioread"),
    ("beartype", "beartype>=0.18.5,<0.19.0"),
    ("diffq", "diffq-fixed"),
    ("einops", "einops"),
    ("julius", "julius"),
    ("librosa", "librosa"),
    ("ml_collections", "ml_collections"),
    ("numba", NUMBA_PACKAGE),
    ("onnx", "onnx-weekly"),
    ("yaml", "pyyaml"),
    ("requests", "requests"),
    ("resampy", "resampy"),
    ("samplerate", "samplerate==0.1.0"),
    ("scipy", "scipy"),
    ("six", "six"),
    ("soundfile", "soundfile"),
    ("flatbuffers", "flatbuffers"),
    ("packaging", "packaging"),
    ("google.protobuf", "protobuf"),
]


def _module_exists(module_name):
    try:
        return importlib.util.find_spec(module_name) is not None
    except (ImportError, AttributeError, ValueError):
        return False


def _recorded_version(package_name):
    """The version on record for a package, or None when it cannot be read.

    A record folder left behind empty by an interrupted install makes Python
    answer with nothing rather than reporting the package as absent, and any
    caller that then searched the answer for text crashed.
    """
    try:
        found = version(package_name)
    except PackageNotFoundError:
        return None
    except Exception:
        return None
    if not isinstance(found, str):
        return None
    found = found.strip()
    return found or None


def _package_exists(package_name):
    return _recorded_version(package_name) is not None


def _audio_runtime_missing(module_name, package_name):
    if not _module_exists(module_name):
        return True
    # Both of these are pinned to one release. A version nobody can read is
    # treated as the wrong release, so the repair reinstalls it rather than
    # trusting a record that says nothing.
    if module_name == "beartype":
        return not (_recorded_version("beartype") or "").startswith("0.18.")
    if module_name == "samplerate":
        return _recorded_version("samplerate") != "0.1.0"
    return False


def _stream_command(cmd, progress_callback):
    """Run one installer command, streaming its output into the log and UI.

    A command that cannot start at all has to come back as a failed exit code
    rather than an exception. The retry that follows only looks at the exit
    code, and the case it exists for -- antivirus removing the downloaded
    installer between choosing it and running it -- shows up exactly here, as
    a file that is suddenly not there.
    """
    append_terminal_log(f"$ {' '.join(cmd)}")
    # Anything this command touches can move NumPy or Numba as a side effect,
    # so the remembered health answer stops being trustworthy the moment it
    # starts.
    invalidate_numeric_runtime_probe()
    output_lines = []
    try:
        process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            encoding="utf-8",
            errors="replace",
            env=installer.subprocess_env(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        assert process.stdout is not None
        for raw_line in process.stdout:
            line = raw_line.rstrip()
            if not line:
                continue
            output_lines.append(line)
            append_terminal_log(line)
            if progress_callback:
                progress_callback("dependency-repair", -1, line)
        return process.wait(timeout=1200), output_lines
    except (OSError, subprocess.SubprocessError) as error:
        message = f"error: could not run the installer: {error}"
        output_lines.append(message)
        append_terminal_log(message)
        return 1, output_lines


def _run_with_fallback(cmd, progress_callback, failure_event, failure_message):
    """Run an installer command; retry once through pip if uv cannot do it.

    uv is downloaded on demand, so it can be missing, quarantined or broken on
    a machine where pip works fine. Falling back keeps such a user on the slow
    install instead of stranding them with a failure they cannot act on.
    """
    code, output_lines = _stream_command(cmd, progress_callback)
    if code == 0:
        return output_lines

    fallback = installer.to_pip_cmd(cmd)
    if fallback is not None:
        summary = installer.summarize_failure(output_lines, code)
        add_log(
            "deps.installer.fallback",
            "Fast installer failed, retrying with the bundled one",
            level="warning",
            details={"error": summary},
        )
        if progress_callback:
            progress_callback("dependency-repair", -1, "Retrying with the bundled installer...")
        _ensure_pip(progress_callback)
        code, output_lines = _stream_command(fallback, progress_callback)
        if code == 0:
            return output_lines

    summary = installer.summarize_failure(output_lines, code)
    add_log(failure_event, failure_message, level="error", details={"error": summary})
    raise RuntimeError(summary)


def _run_pip_install(args, progress_callback=None):
    # Pinned even though this only installs what is missing: resolving one new
    # package can still drag NumPy or PyTorch off the tested versions as a side
    # effect, and the audio engine stops loading when that happens.
    cmd = installer.install_cmd(args, constraints=installer.runtime_constraints_file())
    _ensure_installer(cmd, progress_callback)
    add_log("deps.repair.step", "Running dependency repair command", details={"command": cmd})
    if progress_callback:
        progress_callback("dependency-repair", -1, f"Installing {' '.join(args)}...")

    _run_with_fallback(
        cmd,
        progress_callback,
        "deps.repair.step.error",
        "Dependency repair command failed",
    )
    _prune_unused_package_dirs()


def _run_prepared_install(cmd, progress_callback=None):
    """Run an already-built install command (the mode-switch plan builds its own)."""
    _ensure_installer(cmd, progress_callback)
    _run_with_fallback(
        cmd,
        progress_callback,
        "deps.repair.step.error",
        "Dependency repair command failed",
    )
    _prune_unused_package_dirs()


def _run_pip_uninstall(packages, progress_callback=None):
    cmd = installer.uninstall_cmd(packages)
    if cmd is None:
        return
    _ensure_installer(cmd, progress_callback)
    add_log("deps.repair.step", "Removing conflicting packages", details={"command": cmd})
    if progress_callback:
        progress_callback("dependency-repair", -1, f"Removing {' '.join(packages)}...")

    _run_with_fallback(
        cmd,
        progress_callback,
        "deps.repair.step.error",
        "Package removal failed",
    )


def _ensure_installer(cmd, progress_callback=None):
    """Make sure the tool this command names can actually run.

    uv arrives as a self-contained program, so there is nothing to prepare.
    pip has to exist inside the bundled Python, and on a fresh embeddable
    Python it does not.
    """
    if installer.is_uv_cmd(cmd):
        return
    _ensure_pip(progress_callback)


def _ensure_pip(progress_callback=None):
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-m", "pip", "--version"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if result.returncode == 0:
            return
    except Exception:
        pass

    import os
    import tempfile
    import urllib.request

    if progress_callback:
        progress_callback("dependency-repair", -1, "Bootstrapping pip into bundled Python...")
    tmp = tempfile.NamedTemporaryFile(suffix=".py", delete=False)
    try:
        urllib.request.urlretrieve("https://bootstrap.pypa.io/get-pip.py", tmp.name)
        tmp.close()
        result = subprocess.run(
            [sys.executable, "-I", tmp.name],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode != 0:
            output = (result.stderr or result.stdout or "").strip()
            raise RuntimeError(f"pip bootstrap failed: {output[-500:]}")
    finally:
        os.unlink(tmp.name)



# The probe below starts a fresh Python and imports NumPy and Numba, which
# costs half a second to a second and a half. A mode switch asked it five
# times, and three of those five ran back to back with nothing installed in
# between. The answer is remembered until something actually installs or
# removes a package, at which point every command runner below clears it --
# so the check that exists to catch damage done *during* a switch still runs
# after every step, and only the provably identical repeats are skipped.
_NUMERIC_PROBE = {}


def invalidate_numeric_runtime_probe():
    _NUMERIC_PROBE.clear()


def _numeric_runtime_probe_error():
    """Return why the loaded NumPy/Numba pair is unusable, or None.

    This must run outside the current process. If the probe finds a broken
    NumPy build, pip needs to replace its files; importing NumPy here would
    keep native modules loaded while that replacement happens on Windows.
    """
    if "error" in _NUMERIC_PROBE:
        return _NUMERIC_PROBE["error"]
    _NUMERIC_PROBE["error"] = error = _run_numeric_runtime_probe()
    return error


def _run_numeric_runtime_probe():
    probe = (
        "import numpy\n"
        f"assert numpy.__version__ == {NUMPY_VERSION!r}, "
        "f'Expected NumPy " + NUMPY_VERSION + ", loaded {numpy.__version__}'\n"
        "import numba\n"
        f"assert numba.__version__ == {NUMBA_VERSION!r}, "
        "f'Expected Numba " + NUMBA_VERSION + ", loaded {numba.__version__}'\n"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", probe],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired, OSError) as error:
        return str(error)
    if result.returncode == 0:
        return None
    lines = [
        line.strip()
        for line in ((result.stderr or "") + "\n" + (result.stdout or "")).splitlines()
        if line.strip()
    ]
    return lines[-1] if lines else "NumPy and Numba could not load together"


def _numeric_runtime_ready():
    return _numeric_runtime_probe_error() is None


def _site_packages_dir():
    # The app's embeddable Python is the environment. Never consult PATH or a
    # user/system site directory when cleaning its package records.
    return Path(sys.executable).resolve().parent / "Lib" / "site-packages"


# Installed directories nothing in this app ever reads. onnx ships its own
# test-suite fixtures as ~3,800 directories holding 9 files, and Tauri walks the
# bundled Python on every dev start and every build: its resource walker calls
# itself once per directory it skips and only unwinds when it reaches a file, so
# that many empty directories in a row overflow the build script's stack and the
# build dies before Rust compiles. Removing them also keeps them out of the
# installer.
UNUSED_PACKAGE_DIRS = ("onnx/backend/test/data",)


def _prune_unused_package_dirs():
    """Remove installed directories the app never reads. Never fatal."""
    site_packages = _site_packages_dir()
    if not site_packages.is_dir():
        return []

    removed = []
    for relative in UNUSED_PACKAGE_DIRS:
        target = site_packages.joinpath(*relative.split("/"))
        if not target.is_dir():
            continue
        try:
            shutil.rmtree(target)
        except OSError as error:
            # Leaving it behind only costs disk and a slower build, so a locked
            # file here must not fail an otherwise successful install.
            add_log(
                "deps.unused_dirs.prune_failed",
                "Could not remove an unused package directory",
                level="warning",
                details={"path": str(target), "error": str(error)},
            )
            continue
        removed.append(relative)
    if removed:
        add_log(
            "deps.unused_dirs.pruned",
            "Removed unused package directories",
            details={"removed": removed},
        )
    return removed


def _record_is_readable(record_dir):
    """True when a package record still describes the package it belongs to.

    METADATA is the file that carries the name and version. Without it there
    is nothing left to identify the install by, which is exactly the state an
    interrupted mode switch leaves behind.
    """
    metadata = record_dir / "METADATA"
    try:
        if not metadata.is_file():
            return False
        return bool(metadata.read_bytes().strip())
    except OSError:
        return False


def _prune_unreadable_package_records():
    """Delete package records that no longer say what they installed.

    A half-finished install can leave the record folder on disk with its
    description file gone. Two things then go wrong: reading that package's
    version gives nothing at all, which used to crash the command that opens
    the app, and both installers still see the folder and skip reinstalling
    the package, so the damage never repairs itself. Removing the folder is
    what makes the next install put the package back.

    Only the record folder is ever touched, never the installed code, and a
    folder that still has a description stays exactly where it is.
    """
    site_packages = _site_packages_dir()
    if not site_packages.is_dir():
        return []

    try:
        candidates = sorted(site_packages.glob("*.dist-info"))
    except OSError as error:
        add_log(
            "deps.broken_records.scan_failed",
            "Could not scan for unreadable package records",
            level="warning",
            details={"path": str(site_packages), "error": str(error)},
        )
        return []

    removed = []
    for candidate in candidates:
        if not candidate.is_dir() or _record_is_readable(candidate):
            continue
        try:
            shutil.rmtree(candidate)
        except OSError as error:
            # Setup can still do useful work with the folder in place, so a
            # locked file must not turn into a failed setup.
            add_log(
                "deps.broken_records.prune_failed",
                "Could not remove an unreadable package record",
                level="warning",
                details={"path": str(candidate), "error": str(error)},
            )
            continue
        removed.append(candidate.name)

    if removed:
        add_log(
            "deps.broken_records.pruned",
            "Removed package records that no longer describe their package",
            details={"removed": removed},
        )
    return removed


def _prune_stale_numeric_metadata():
    """Remove only obsolete NumPy/Numba version records after a good probe."""
    if not _numeric_runtime_ready():
        return []

    site_packages = _site_packages_dir()
    if not site_packages.is_dir():
        return []

    removed = []
    expected = {
        "numpy": f"numpy-{NUMPY_VERSION}.dist-info".lower(),
        "numba": f"numba-{NUMBA_VERSION}.dist-info".lower(),
    }
    for package, expected_name in expected.items():
        for candidate in site_packages.glob(f"{package}-*.dist-info"):
            if not candidate.is_dir() or candidate.name.lower() == expected_name:
                continue
            try:
                shutil.rmtree(candidate)
            except OSError as error:
                raise RuntimeError(
                    f"The audio runtime is repaired, but the stale package record "
                    f"{candidate.name} could not be removed: {error}"
                ) from error
            removed.append(candidate.name)
    if removed:
        add_log(
            "deps.numeric_metadata.pruned",
            "Removed stale numeric package records",
            details={"removed": removed},
        )
    return removed


def _repair_numeric_runtime(progress_callback=None):
    _run_prepared_install(
        installer.install_cmd(
            [NUMPY_PACKAGE, NUMBA_PACKAGE],
            upgrade=True,
            reinstall=True,
        ),
        progress_callback,
    )
    error = _numeric_runtime_probe_error()
    if error:
        raise RuntimeError(
            "NumPy and Numba were reinstalled, but audio processing still cannot start. "
            f"Last load error: {error}"
        )
    _prune_stale_numeric_metadata()


def _torch_import_error():
    try:
        import torch

        _ = torch.__version__
        return None
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


def _install_torch(gpu, progress_callback=None, force=False):
    from .gpu import TORCH_CPU_INDEX, TORCH_CUDA_INDEX

    index_url = TORCH_CUDA_INDEX if gpu else TORCH_CPU_INDEX
    # Scoped to the PyTorch packages: the unscoped form lets uv rewrite every
    # package in their dependency chain, which is how an unrelated library
    # ends up downgraded to whatever PyTorch's own download site happens to
    # carry.
    names = [package.split("==")[0] for package in TORCH_PACKAGES] if force else None
    _run_prepared_install(
        installer.install_cmd(
            TORCH_PACKAGES,
            index_url=index_url,
            upgrade_packages=names,
            reinstall_packages=names,
            constraints=installer.runtime_constraints_file(),
        ),
        progress_callback,
    )


def _torch_ready(gpu):
    try:
        import torch

        if gpu:
            return torch.cuda.is_available()
        return True
    except Exception:
        return False


def _onnxruntime_import_error():
    try:
        import onnxruntime as ort

        _ = ort.get_available_providers()
        return None
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


def _ort_cuda_probe():
    # Probe in a subprocess: importing onnxruntime here would pin its DLLs in
    # this process, and Windows would then block the pip uninstall/reinstall a
    # failed probe leads to.
    code = (
        "import sys, onnxruntime; "
        "sys.exit(0 if 'CUDAExecutionProvider' in onnxruntime.get_available_providers() else 1)"
    )
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            timeout=120,
        )
        return result.returncode == 0
    except Exception:
        return False


def _ort_still_imports():
    """True when the installed onnxruntime module still loads. Checked in a
    subprocess for the same reason as _ort_cuda_probe."""
    code = "import onnxruntime; onnxruntime.get_available_providers()"
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-c", code],
            capture_output=True,
            timeout=120,
        )
        return result.returncode == 0
    except Exception:
        return False


# Set by the desktop app on every job it starts, one value per app launch.
APP_SESSION_ENV = "ULTIMATE_AMV_APP_SESSION"


def _download_failure_file():
    return STATE_DIR / "gpu-runtime-download-failed.json"


def _replacement_failed_this_session():
    """True when a job started by this same app launch already failed to
    download the CUDA 12 runtime. Runs outside the app (no session) always
    try again, and so does the next launch."""
    session = os.environ.get(APP_SESSION_ENV, "").strip()
    if not session:
        return False
    try:
        record = json.loads(_download_failure_file().read_text(encoding="utf-8"))
    except Exception:
        return False
    return isinstance(record, dict) and record.get("session") == session


def _remember_replacement_failed(error):
    session = os.environ.get(APP_SESSION_ENV, "").strip()
    if not session:
        return
    try:
        path = _download_failure_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"session": session, "error": str(error)}), encoding="utf-8")
    except Exception:
        pass


def _forget_replacement_failed():
    if not os.environ.get(APP_SESSION_ENV, "").strip():
        return
    try:
        _download_failure_file().unlink()
    except Exception:
        pass


def _runtime_ready(gpu):
    if not gpu:
        return _onnxruntime_import_error() is None
    if not _package_exists("onnxruntime-gpu"):
        return False
    if _package_exists("onnxruntime"):
        # Both runtime dists registered: they ship the same onnxruntime module
        # directory, so whichever installed last owns the files and pip's
        # metadata is stale. Treat as broken so the repair reinstalls cleanly.
        return False
    if not installer.gpu_runtime_acceptable(installer.gpu_runtime_build()):
        # Not the pinned CUDA 12 build. A CUDA 13 build passes the provider
        # probe below while running everything on the processor, so the
        # probe alone would never trigger the replacement.
        return False
    # Dist metadata alone can lie (a CPU build may have clobbered the files),
    # so ask the installed module which providers its build actually has.
    return _ort_cuda_probe()


def _install_runtime(gpu, progress_callback=None):
    # The CPU and GPU ONNX runtimes ship the same module directory, so having
    # both installed leaves two records claiming the same files and the loser
    # describing something that is not on disk. Only the unwanted one is
    # removed: removing the wanted one first would mean a failed download
    # leaves the user with no runtime at all, which is the situation the
    # install-over rule exists to prevent.
    #
    # The wanted one is then reinstalled outright rather than installed,
    # because removing its twin can take shared files with it while leaving
    # its record intact -- and a plain install trusts that record and does
    # nothing.
    #
    # The GPU runtime is named as the exact pinned wheel (CUDA 12); the bare
    # name would also be pinned by the constraints file, but naming it keeps
    # the command correct on its own.
    wanted = "onnxruntime-gpu" if gpu else "onnxruntime"
    opposite = "onnxruntime" if gpu else "onnxruntime-gpu"
    if _package_exists(opposite):
        _run_pip_uninstall([opposite], progress_callback)
    _run_prepared_install(
        installer.install_cmd(
            [ONNXRUNTIME_GPU_PACKAGE if gpu else wanted],
            upgrade_packages=[wanted],
            reinstall_packages=[wanted],
            constraints=installer.runtime_constraints_file(),
        ),
        progress_callback,
    )


def missing_feature_dependencies(feature, gpu=False):
    req = FEATURE_REQUIREMENTS.get(feature)
    if req is None:
        raise ValueError(f"Unknown dependency feature: {feature}")

    missing = []
    for module_name, package_name in req["modules"]:
        if not _module_exists(module_name):
            missing.append((module_name, package_name))
    for package_name in req.get("packages", []):
        if not _package_exists(package_name):
            missing.append((package_name, package_name))

    if feature == "audio":
        for module_name, package_name in AUDIO_RUNTIME_MODULES:
            if _audio_runtime_missing(module_name, package_name):
                missing.append((module_name, package_name))
        if not _runtime_ready(gpu):
            missing.append(("onnxruntime", "onnxruntime-gpu" if gpu else "onnxruntime"))
        if not _torch_ready(gpu):
            missing.append(("torch", "torch CUDA" if gpu else "torch CPU"))
        if not _numeric_runtime_ready():
            missing.append(("numeric_runtime", f"{NUMPY_PACKAGE} + {NUMBA_PACKAGE}"))
    elif feature == "clip_gpu":
        if not _torch_ready(True):
            missing.append(("torch", "torch CUDA"))
    elif feature == "bgremove_gpu":
        if not _runtime_ready(True):
            missing.append(("onnxruntime", "onnxruntime-gpu"))
    elif feature == "bgremove_cpu":
        if not _runtime_ready(False):
            missing.append(("onnxruntime", "onnxruntime"))

    return missing


def ensure_feature_dependencies(feature, gpu=False, progress_callback=None):
    missing = missing_feature_dependencies(feature, gpu=gpu)
    if not missing:
        if feature == "audio":
            # A fixed update can restore the correct module files while stale
            # dist-info records from the broken update remain. Remove those
            # records before pip has another chance to trust them.
            _prune_stale_numeric_metadata()
        return False

    labels = [package for _module, package in missing]
    add_log(
        "deps.repair.start",
        "Repairing missing feature dependencies",
        details={"feature": feature, "gpu": gpu, "missing": labels},
    )
    if progress_callback:
        progress_callback("dependency-repair", -1, f"Repairing missing dependencies: {', '.join(labels)}")

    if any(module == "torch" for module, _package in missing):
        _install_torch(gpu, progress_callback, force=_module_exists("torch"))

    runtime_kept_as_is = False
    if any(module == "onnxruntime" for module, _package in missing):
        # A GPU runtime that is installed but is not the pinned CUDA 12 build
        # still works, on the processor. Replacing it is a 333 MB download;
        # if that fails (offline, blocked), the job carries on with the build
        # it has, as it did before the pin existed, instead of failing. The
        # startup check keeps offering the replacement. Only when it still
        # loads, though: removing the processor twin first can take the shared
        # module files with it while the GPU build's record stays, and a job
        # started on that would crash partway instead of failing up front.
        #
        # A failed download is remembered until the app restarts, so later
        # jobs of the same launch go straight to the processor instead of each
        # waiting through another failed 333 MB download. The repair in
        # Settings and on the startup screen does not read this and always
        # tries.
        build = installer.gpu_runtime_build() if gpu else None
        wrong_build_present = build is not None and not installer.is_locked_gpu_runtime(build)
        if wrong_build_present and _replacement_failed_this_session() and _ort_still_imports():
            runtime_kept_as_is = True
            add_log(
                "deps.gpu_runtime.replace_skipped",
                "The CUDA 12 runtime download already failed in this app session; this job runs on the processor",
                level="warning",
                details={"feature": feature, "installed": installer.describe_gpu_runtime(build)},
            )
            if progress_callback:
                progress_callback(
                    "dependency-repair",
                    -1,
                    "The graphics card runtime could not be downloaded earlier; this job runs on the processor.",
                )
    if any(module == "onnxruntime" for module, _package in missing) and not runtime_kept_as_is:
        try:
            _install_runtime(gpu, progress_callback)
            _forget_replacement_failed()
        except Exception as error:
            if not (wrong_build_present and installer.gpu_runtime_build() is not None and _ort_still_imports()):
                raise
            _remember_replacement_failed(error)
            runtime_kept_as_is = True
            add_log(
                "deps.gpu_runtime.replace_failed",
                "Could not replace the GPU runtime with the CUDA 12 build; this job runs on the processor",
                level="warning",
                details={"feature": feature, "installed": installer.describe_gpu_runtime(build), "error": str(error)},
            )
            if progress_callback:
                progress_callback(
                    "dependency-repair",
                    -1,
                    "Could not download the graphics card runtime; this job runs on the processor.",
                )

    pip_packages = []
    for module_name, package_name in missing:
        if module_name in {"torch", "onnxruntime", "numeric_runtime"}:
            continue
        if package_name not in pip_packages:
            pip_packages.append(package_name)
    if pip_packages:
        _run_pip_install(pip_packages, progress_callback)

    if feature == "audio" and not _numeric_runtime_ready():
        # Re-check after every other installation. A transitive dependency
        # must not be allowed to replace the verified pair mid-repair.
        _repair_numeric_runtime(progress_callback)

    if feature == "audio":
        _prune_stale_numeric_metadata()

    remaining = missing_feature_dependencies(feature, gpu=gpu)
    if runtime_kept_as_is:
        remaining = [(module, package) for module, package in remaining if module != "onnxruntime"]
    if remaining:
        labels = [package for _module, package in remaining]
        torch_error = _torch_import_error() if any(module == "torch" for module, _package in remaining) else None
        if torch_error:
            raise RuntimeError(
                "Dependency repair finished, but PyTorch still cannot load. "
                f"Last import error: {torch_error}. "
                "Run the setup again; if it repeats, reset hardware dependencies from manager.bat and reinstall."
            )
        onnxruntime_error = _onnxruntime_import_error() if any(module == "onnxruntime" for module, _package in remaining) else None
        if onnxruntime_error:
            raise RuntimeError(
                "Dependency repair finished, but ONNX Runtime still cannot load. "
                f"Last import error: {onnxruntime_error}. "
                "Close the app completely and run setup again; if it repeats, reset hardware dependencies from manager.bat and reinstall."
            )
        raise RuntimeError(f"Dependency repair finished but these packages are still missing: {', '.join(labels)}")

    add_log("deps.repair.complete", "Dependency repair completed", details={"feature": feature, "gpu": gpu})
    if progress_callback:
        progress_callback("dependency-repair", -1, "Dependency repair complete")
    return True


def repair_missing_module(module_name, gpu=False, progress_callback=None):
    package_name = KNOWN_MODULE_PACKAGES.get(module_name)
    if gpu and module_name in GPU_MODULE_PACKAGES:
        package_name = GPU_MODULE_PACKAGES[module_name]
    if not package_name:
        return False
    if _module_exists(module_name) and module_name != "torch":
        return False

    add_log(
        "deps.repair.module.start",
        "Repairing missing Python module",
        details={"module": module_name, "package": package_name, "gpu": gpu},
    )
    if module_name == "torch":
        _install_torch(gpu, progress_callback, force=_module_exists("torch"))
    elif module_name == "onnxruntime":
        _install_runtime(gpu, progress_callback)
    else:
        _run_pip_install([package_name], progress_callback)
    return True
