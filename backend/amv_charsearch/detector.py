"""Anime character detectors (DeepGHS, MIT) on plain onnxruntime.

Pre and post processing reproduce imgutils' generic/yolo.py (resize straight
to the model size, CHW float / 255, YOLOv8 output, greedy NMS, boxes scaled
back to the frame) without importing imgutils, which installs software by
itself on first use. Checked on real Kaguya frames on 2026-11-13: both
models load (640 x 640, one class) and find characters; about 95 ms per
720p frame on the CPU. On the GPU (2026-11-14, RTX 5060 Ti, CUDA 13
runtime folder, see gpu_runtime.py) frames go several at a time (GPU_BATCH),
about 6 ms each.
"""

import hashlib
import json
import os
import sys
import urllib.request
from dataclasses import dataclass
from pathlib import Path

import numpy as np


@dataclass(frozen=True)
class DetectorSpec:
    key: str
    label: str
    url: str
    size: int
    sha256: str
    relative_path: str
    confidence: float
    iou: float


DETECTORS = {
    "person": DetectorSpec(
        key="person",
        label="Whole body (DeepGHS person_detect_v1.3_s, MIT)",
        url="https://huggingface.co/deepghs/anime_person_detection/resolve/main/person_detect_v1.3_s/model.onnx",
        size=44583231,
        sha256="6da88929438cd442e31e45ff4f934dd2d7eb9cf7a423c22885d650ee52550f90",
        relative_path="models/deepghs/person_detect_v1.3_s/model.onnx",
        confidence=0.324,
        iou=0.5,
    ),
    "head": DetectorSpec(
        key="head",
        label="Head only (DeepGHS head_detect_v2.0_s, MIT)",
        url="https://huggingface.co/deepghs/anime_head_detection/resolve/main/head_detect_v2.0_s/model.onnx",
        size=44585386,
        sha256="6679f9b71192298bbf174d82e9e5581c3237b0c3dc67deace7cdbf686b070a00",
        relative_path="models/deepghs/head_detect_v2.0_s/model.onnx",
        confidence=0.413,
        iou=0.7,
    ),
    # The "no face visible" check (faces.py): run on whole stills, never used
    # to cut heads out. Size and SHA-256 from the repo's file listing, as
    # measured by the junk-filter experiment (2026-11-15).
    "face": DetectorSpec(
        key="face",
        label="Face (DeepGHS face_detect_v1.4_s, MIT)",
        url="https://huggingface.co/deepghs/anime_face_detection/resolve/main/face_detect_v1.4_s/model.onnx",
        size=44583229,
        sha256="403b5bc93b6ff789b7d183418df4a1364049bac00c24acd927604a7ff6891483",
        relative_path="models/deepghs/face_detect_v1.4_s/model.onnx",
        confidence=0.307,  # the model's published best threshold (threshold.json)
        iou=0.7,           # imgutils detect_faces default
    ),
}


def tools_dir():
    configured = os.environ.get("ULTIMATE_AMV_TOOLS_DIR")
    if configured:
        return Path(configured).expanduser().resolve()
    return Path(sys.executable).resolve().parent.parent / "tools"


MODELS_ROOT_ENV = "ULTIMATE_AMV_CHARSEARCH_MODELS_ROOT"


def models_root():
    """Folder holding models/ (the detector and matcher files). The app's tools
    folder, unless the development-only variable points elsewhere (the desktop
    shell strips it from release builds), which lets a developer show the
    first-run download without touching the real model files."""
    configured = os.environ.get(MODELS_ROOT_ENV, "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    return tools_dir()


def detector_spec(key):
    if key not in DETECTORS:
        raise ValueError(f"Unknown detector '{key}'. Available detectors: {', '.join(DETECTORS)}.")
    return DETECTORS[key]


def model_path(spec, root=None):
    return Path(root or models_root()) / spec.relative_path


def model_present(spec, root=None):
    target = model_path(spec, root)
    return target.is_file() and target.stat().st_size == spec.size


def ensure_model(spec, root=None, progress=None, opener=urllib.request.urlopen):
    """Download the model once. A file already present with the right size is
    trusted and never fetched again (slow network). A new download goes to a
    .part file and is renamed only after its size and SHA-256 match."""
    target = model_path(spec, root)
    if target.is_file() and target.stat().st_size == spec.size:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    digest = hashlib.sha256()
    received = 0
    with opener(spec.url, timeout=60) as response, partial.open("wb") as handle:
        while True:
            block = response.read(1024 * 1024)
            if not block:
                break
            handle.write(block)
            digest.update(block)
            received += len(block)
            if progress:
                progress(received, spec.size)
    if received != spec.size or digest.hexdigest() != spec.sha256:
        partial.unlink(missing_ok=True)
        raise RuntimeError(f"Downloaded {spec.key} detector failed its size or checksum check; nothing was kept.")
    os.replace(partial, target)
    return target


def nms(boxes, scores, iou_threshold):
    x1, y1, x2, y2 = boxes[:, 0], boxes[:, 1], boxes[:, 2], boxes[:, 3]
    areas = (x2 - x1 + 1) * (y2 - y1 + 1)
    order = scores.argsort()[::-1]
    keep = []
    while order.size > 0:
        first = order[0]
        keep.append(int(first))
        xx1 = np.maximum(x1[first], x1[order[1:]])
        yy1 = np.maximum(y1[first], y1[order[1:]])
        xx2 = np.minimum(x2[first], x2[order[1:]])
        yy2 = np.minimum(y2[first], y2[order[1:]])
        inter = np.maximum(0.0, xx2 - xx1 + 1) * np.maximum(0.0, yy2 - yy1 + 1)
        iou = inter / (areas[first] + areas[order[1:]] - inter)
        order = order[np.where(iou <= iou_threshold)[0] + 1]
    return keep


def decode_output(output, confidence, iou, frame_size, input_size, labels):
    """output: (4 + classes, boxes) from one image. Returns [(box, label, score)]."""
    scores_all = output[4:, :]
    best = scores_all.max(axis=0)
    picked = output[:, best > confidence].T
    if not picked.size:
        return []
    centre = picked[:, :4]
    boxes = np.empty_like(centre)
    boxes[:, 0] = centre[:, 0] - centre[:, 2] / 2
    boxes[:, 1] = centre[:, 1] - centre[:, 3] / 2
    boxes[:, 2] = centre[:, 0] + centre[:, 2] / 2
    boxes[:, 3] = centre[:, 1] + centre[:, 3] / 2
    class_scores = picked[:, 4:]
    keep = nms(boxes, class_scores.max(axis=1), iou)
    frame_w, frame_h = frame_size
    input_w, input_h = input_size
    results = []
    for index in keep:
        x0, y0, x1, y1 = boxes[index]
        box = [
            int(round(float(np.clip(x0 / input_w * frame_w, 0, frame_w)))),
            int(round(float(np.clip(y0 / input_h * frame_h, 0, frame_h)))),
            int(round(float(np.clip(x1 / input_w * frame_w, 0, frame_w)))),
            int(round(float(np.clip(y1 / input_h * frame_h, 0, frame_h)))),
        ]
        label_index = int(class_scores[index].argmax())
        results.append((box, labels[label_index], float(class_scores[index][label_index])))
    return results


# Frames per detector call on the GPU: three scenes of three stills. Measured
# 2026-11-18 on an RTX 5060 Ti: 5.8 ms per still at 9 against 5.3 ms at 16,
# for about half the graphics memory (0.9 GB against 1.7 GB for the head
# finder); 16 also split every three-scene step into 16 + 2.
GPU_BATCH = 9
CPU_BATCH = 1    # the CPU gains nothing from batching and batch 1 keeps CPU results bit-identical to before


class Detector:
    def __init__(self, spec, model_file, use_gpu=True, log=lambda message: None):
        from . import gpu_runtime

        self.spec = spec
        self.model_file = model_file
        self.log = log
        self.session = gpu_runtime.create_session(model_file, use_gpu, log=log,
                                                  cap_mb=gpu_runtime.SESSION_CAP_MB["detector"])
        self.providers = list(self.session.get_providers())
        self.device = gpu_runtime.session_device(self.providers)
        self.batch_size = GPU_BATCH if self.device == "gpu" else CPU_BATCH
        meta = self.session.get_modelmeta().custom_metadata_map
        size = json.loads(meta["imgsz"]) if "imgsz" in meta else [640, 640]
        # imgutils reads imgsz as (width, height); both detectors are square
        # 640 x 640, so the order only matters for a future non-square model.
        self.input_size = (int(size[0]), int(size[1]))
        names = meta.get("names", "{0: 'character'}")
        self.labels = _parse_names(names)

    def prepare_input(self, image):
        """PIL image -> (3, H, W) float32 model input. Safe to call from worker threads."""
        resized = image.convert("RGB").resize(self.input_size)
        return np.asarray(resized, dtype=np.float32).transpose(2, 0, 1) / 255.0

    def detect(self, image, confidence=None, iou=None):
        """image: PIL RGB. Returns [(box, label, score)] in image pixels."""
        return self.detect_prepared([self.prepare_input(image)], [image.size], confidence, iou)[0]

    def detect_prepared(self, inputs, sizes, confidence=None, iou=None):
        """inputs: prepare_input() arrays; sizes: each original (width, height).
        Runs the model batch_size frames at a time; one result list per input."""
        results = []
        offset = 0
        while offset < len(inputs):
            size_now = max(1, self.batch_size)  # smaller once a failed graphics card call moved it to the processor
            data = np.stack(inputs[offset:offset + size_now])
            output = self._run(data)
            done, offset = offset, offset + size_now
            for row, size in zip(output, sizes[done:offset]):
                results.append(decode_output(
                    row,
                    self.spec.confidence if confidence is None else confidence,
                    self.spec.iou if iou is None else iou,
                    size,
                    self.input_size,
                    self.labels,
                ))
        return results

    def _run(self, data):
        """One model call. A graphics card call that fails (out of graphics
        memory on a small card, a driver fault) never stops the job: the
        detector moves to the processor for the rest of this run and redoes
        that call there, one frame at a time like any processor run."""
        from . import gpu_runtime

        try:
            (output,) = gpu_runtime.run(self.session, ["output0"], {"images": data})
            return output
        except Exception as error:  # noqa: BLE001 - see the docstring
            if self.device != "gpu":
                raise
            self.log(f"The graphics card failed on the {self.spec.key} finder ({type(error).__name__}: "
                     f"{str(error)[:300]}); it continues on the processor.")
            self.session = gpu_runtime.create_session(self.model_file, False, log=self.log)
            self.providers = list(self.session.get_providers())
            self.device = gpu_runtime.session_device(self.providers)
            self.batch_size = CPU_BATCH
            return np.concatenate([self._run(data[n:n + 1]) for n in range(len(data))])


DEFAULT_PADDING = 0.1   # each side of a box grows by 10 percent of its size
MIN_BOX_SIDE = 32       # pixels at 720p; smaller boxes are too small to identify


def cutting_settings(key, padding=DEFAULT_PADDING, min_side=MIN_BOX_SIDE):
    """Everything that changes which cutouts come out; hashed into cache keys."""
    spec = detector_spec(key)
    return {"detector": spec.key, "url": spec.url, "confidence": spec.confidence, "iou": spec.iou,
            "padding": padding, "minSide": min_side}


def cutout_boxes(detections, frame_size, padding=DEFAULT_PADDING, min_side=MIN_BOX_SIDE):
    """Turn detector output into cutout records: the detector box, the padded
    crop box (clipped to the frame), label and confidence. Boxes whose
    shorter side is under min_side (scaled from 720p) are dropped."""
    width, height = frame_size
    smallest = min_side * height / 720.0
    cutouts = []
    for box, label, score in detections:
        x0, y0, x1, y1 = box
        if min(x1 - x0, y1 - y0) < smallest:
            continue
        pad_x, pad_y = (x1 - x0) * padding, (y1 - y0) * padding
        crop = [
            max(0, int(round(x0 - pad_x))), max(0, int(round(y0 - pad_y))),
            min(width, int(round(x1 + pad_x))), min(height, int(round(y1 + pad_y))),
        ]
        cutouts.append({"box": [int(v) for v in box], "cropBox": crop, "label": str(label), "score": round(float(score), 4)})
    return cutouts


def create_detector(key, device="auto", root=None, progress=None, log=lambda message: None):
    """Download (once) and load a detector. device "cpu" forces the CPU;
    "auto"/"gpu" try CUDA first and fall back to the CPU. Uses the app's
    onnxruntime, or the GPU runtime folder's (see gpu_runtime); never
    installs anything."""
    spec = detector_spec(key)
    path = ensure_model(spec, root=root, progress=progress)
    return Detector(spec, path, use_gpu=device != "cpu", log=log)


def _parse_names(text):
    """Ultralytics stores names as a Python dict literal like {0: 'person'}."""
    import ast

    names = ast.literal_eval(text)
    return [names[index] for index in range(len(names))]
