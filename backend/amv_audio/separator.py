import io
import logging
import os
import re
import sys
from pathlib import Path

from .config import MODELS_DIR, add_recent_file, ensure_dirs
from .hardware import get_hw_info
from .models import get_active_model, get_model_display_name, get_model_settings


class TqdmCapture(io.StringIO):
    TQDM_PATTERN = re.compile(r"(\d+)%\|")

    def __init__(self, callback=None, original_stderr=None):
        super().__init__()
        self.callback = callback
        self.original_stderr = original_stderr or sys.__stderr__
        self.last_percent = -1
        self.sent_indeterminate = False

    def write(self, text):
        if self.original_stderr:
            self.original_stderr.write(text)
        cleaned = text.strip()
        if self.callback and cleaned:
            match = self.TQDM_PATTERN.search(cleaned)
            if match:
                percent = int(match.group(1))
                if percent != self.last_percent:
                    self.last_percent = percent
                    self.callback(percent, cleaned)
            elif not self.sent_indeterminate and ("iB" in cleaned or "B/s" in cleaned):
                self.sent_indeterminate = True
                self.callback(-1, cleaned)
        return super().write(text)

    def flush(self):
        if self.original_stderr:
            self.original_stderr.flush()
        super().flush()


def _last_separator_failure(stderr_text):
    """Extract the useful reason that audio-separator logs before returning []."""
    lines = [line.strip() for line in (stderr_text or "").splitlines() if line.strip()]
    for line in reversed(lines):
        if "Failed to process file " not in line:
            continue
        # The file path may contain the Windows drive colon. The final colon
        # separates that path from the actual processing failure.
        _prefix, separator, reason = line.rpartition(": ")
        if separator and reason:
            return reason
        return line
    return None


def _pad_audio_if_needed(input_path, output_dir):
    try:
        from pydub import AudioSegment

        pydub_ok = True
    except ImportError:
        AudioSegment = None
        pydub_ok = False

    temp_input_path = None
    processing_input = str(input_path)
    is_padded = False
    original_duration_ms = 0

    if pydub_ok:
        audio = AudioSegment.from_file(str(input_path))
        original_duration_ms = len(audio)
        if original_duration_ms < 10000:
            padding = 10000 - original_duration_ms + 1000
            padded = audio + AudioSegment.silent(duration=padding)
            temp_input_path = output_dir / f"temp_{input_path.stem}.wav"
            padded.export(str(temp_input_path), format="wav")
            processing_input = str(temp_input_path)
            is_padded = True

    return processing_input, temp_input_path, is_padded, original_duration_ms, pydub_ok


def _keep_on_processor(separator):
    """Run the whole separation on the processor.

    For cards older than GTX 16 / RTX 20 (hw["card_too_old"]): audio-separator
    would pick the card because PyTorch reports it, but neither the app's
    CUDA PyTorch nor the CUDA 12 ONNX runtime has complete code for it. Must
    be called before load_model, which hands these settings to the model.
    """
    separator.torch_device = separator.torch_device_cpu
    separator.onnx_execution_provider = ["CPUExecutionProvider"]


def _device_label(separator, model_settings, hw):
    """Where the loaded model really runs, for the progress line.

    An ONNX model (Kim Vocal 2) runs in an ONNX runtime session, which is on
    the card only when the runtime can really use it (hw["onnx_device"],
    from a test session). A PyTorch model (BS-Roformer) runs on PyTorch's
    device. Before, Kim Vocal 2 on the card was labelled "CPU", and a model
    on the processor could be labelled "CUDA".
    """
    model = getattr(separator, "model_instance", None)
    if getattr(model, "uses_pytorch_inference", None) is False:
        providers = getattr(separator, "onnx_execution_provider", None) or []
        on_gpu = "CUDAExecutionProvider" in providers and hw.get("onnx_device") == "gpu"
    else:
        on_gpu = str(getattr(separator, "torch_device", "") or "").startswith("cuda")
    if not on_gpu:
        return "CPU"
    return "CUDA (FP16)" if model_settings.get("fp16") else "CUDA"


def _run_audio_separator(processing_input, output_dir, model_name, model_settings, hw, progress_callback, output_format):
    from audio_separator.separator import Separator

    if progress_callback:
        progress_callback("loading", -1, "Loading AI model...")

    mdx_params = {}
    vr_params = {}
    if model_settings["fp16"]:
        mdx_params["enable_fp16"] = True
    if model_settings["batch_size"] > 1:
        mdx_params["batch_size"] = model_settings["batch_size"]
        vr_params["batch_size"] = model_settings["batch_size"]

    sep_config = {
        "log_level": logging.ERROR,
        "model_file_dir": str(MODELS_DIR),
        "output_dir": str(output_dir),
        "output_format": output_format.upper(),
    }
    if mdx_params:
        sep_config["mdx_params"] = mdx_params
    if vr_params:
        sep_config["vr_params"] = vr_params
    if model_settings.get("fp16") and hw.get("gpu_type") != "cpu":
        sep_config["use_autocast"] = True

    phase = {"name": "model-download"}

    def on_tqdm_progress(percent, _raw_text):
        if not progress_callback:
            return
        if phase["name"] == "model-download":
            progress_callback("model-download", percent, "Downloading AI model files...")
        elif percent >= 0:
            progress_callback("processing", percent, f"{percent}% complete")

    original_stderr = sys.stderr
    capture = TqdmCapture(callback=on_tqdm_progress, original_stderr=original_stderr)
    try:
        sys.stderr = capture
        separator = Separator(**sep_config)
        if hw.get("card_too_old"):
            _keep_on_processor(separator)
        separator.load_model(model_filename=model_name)
        phase["name"] = "processing"

        if progress_callback:
            device_label = _device_label(separator, model_settings, hw)
            progress_callback("processing", 0, f"Processing on {device_label}...")
        output_files = separator.separate(processing_input)
    finally:
        sys.stderr = original_stderr

    if not output_files:
        reason = _last_separator_failure(capture.getvalue())
        if reason:
            raise RuntimeError(f"Audio separation failed: {reason}")
        raise RuntimeError("Audio separation produced no output files and reported no cause")

    return output_files


def _process_output_files(output_files, input_path, output_dir, is_padded, pydub_ok, original_duration_ms, output_format):
    clean_stem = input_path.stem.replace(" (original)", "")
    outputs = []
    original_backup = None

    if "(original)" not in input_path.stem:
        backup_path = output_dir / f"{input_path.stem} (original){input_path.suffix}"
        if not backup_path.exists():
            try:
                os.rename(str(input_path), str(backup_path))
                original_backup = str(backup_path)
            except OSError as exc:
                logging.warning("Could not backup original file: %s", exc)

    for item in output_files:
        src = Path(item)
        if not src.is_absolute():
            src = output_dir / item
        if not src.exists():
            continue

        if is_padded and pydub_ok:
            try:
                from pydub import AudioSegment
                AudioSegment.from_file(str(src))[:original_duration_ms].export(str(src), format=output_format)
            except Exception as exc:
                logging.warning("Could not trim padded audio: %s", exc)

        suffix = f"[{_stem_label(src.name)}]"
        dst = output_dir / f"{clean_stem} {suffix}{src.suffix}"
        if str(dst) in outputs:
            # Two stems of this run mapped to one name: keep both.
            dst = output_dir / f"{clean_stem} {suffix} ({len(outputs) + 1}){src.suffix}"
        if dst.exists():
            # Left over from an earlier run of the same file: replaced.
            os.remove(str(dst))
        os.rename(str(src), str(dst))
        outputs.append(str(dst))

    return outputs, original_backup


# audio-separator names each stem "<input>_(<Stem>)_<model>.<ext>".
_STEM_IN_NAME = re.compile(r"_\(([^()]+)\)_[^()]*$")


def _stem_label(file_name):
    """"vocals", "instrumental", or the stem's own name, read from the part
    of the file name audio-separator reserves for it.

    Searching the whole name for "vocal" (as before) also matched the model
    name: both Kim Vocal 2 stems ("..._(Instrumental)_Kim_Vocal_2.wav")
    became "[vocals]", and the second overwrote the first.
    """
    match = _STEM_IN_NAME.search(Path(file_name).stem)
    stem = (match.group(1) if match else "").strip().lower()
    if not stem:
        return "vocals" if "vocal" in file_name.lower() else "instrumental"
    if stem in {"instrumental", "no vocals", "no_vocals", "accompaniment"}:
        return "instrumental"
    if "vocal" in stem:
        return "vocals"
    return stem


def _cleanup_resources(temp_input_path):
    if temp_input_path and temp_input_path.exists():
        try:
            temp_input_path.unlink()
        except OSError:
            pass

    try:
        import torch

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except ImportError:
        pass


def run_separation(input_file, model_name=None, progress_callback=None, output_format="wav"):
    ensure_dirs()
    input_path = Path(input_file)
    if not input_path.is_file():
        raise FileNotFoundError(f"Input file not found: {input_file}")

    output_format = (output_format or "wav").lower()
    if output_format not in {"wav", "mp3"}:
        output_format = "wav"

    hw = get_hw_info()
    if model_name is None:
        model_name = get_active_model(hw)
    model_settings = get_model_settings(model_name, hw)

    output_dir = input_path.parent
    temp_input_path = None

    try:
        processing_input, temp_input_path, is_padded, original_duration_ms, pydub_ok = _pad_audio_if_needed(
            input_path, output_dir
        )

        output_files = _run_audio_separator(
            processing_input, output_dir, model_name, model_settings, hw, progress_callback, output_format
        )

        if progress_callback:
            progress_callback("finalizing", 96, "Saving stems...")

        outputs, original_backup = _process_output_files(
            output_files, input_path, output_dir, is_padded, pydub_ok, original_duration_ms, output_format
        )

        add_recent_file(str(input_path))

        if progress_callback:
            progress_callback("complete", 100, "Extraction complete")

        return {"ok": True, "outputs": outputs}
    finally:
        _cleanup_resources(temp_input_path)
