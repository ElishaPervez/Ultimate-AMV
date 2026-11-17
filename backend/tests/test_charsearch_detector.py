import io

import numpy as np
import pytest

from amv_charsearch import detector


def test_overlapping_boxes_collapse_to_the_most_confident_one():
    # Two near-identical boxes and one far away, in a 640 model space.
    output = np.zeros((5, 3), dtype=np.float32)
    output[:4, 0] = [100, 100, 50, 50]
    output[:4, 1] = [102, 101, 50, 50]
    output[:4, 2] = [400, 400, 60, 60]
    output[4] = [0.9, 0.8, 0.7]
    found = detector.decode_output(output, 0.3, 0.5, (1280, 720), (640, 640), ["person"])
    assert len(found) == 2
    assert found[0][2] == pytest.approx(0.9)
    # Scaled back to the 1280 x 720 frame: x doubles, y times 720/640.
    assert found[0][0] == [150, 84, 250, 141]


def test_nothing_above_the_confidence_line_means_no_cutouts():
    output = np.zeros((5, 2), dtype=np.float32)
    output[4] = [0.1, 0.2]
    assert detector.decode_output(output, 0.3, 0.5, (100, 100), (640, 640), ["head"]) == []


def test_unknown_detector_fails_clearly():
    with pytest.raises(ValueError, match="Unknown detector 'eyes'"):
        detector.detector_spec("eyes")


def test_the_face_model_is_fetched_like_the_head_finder():
    face, head = detector.detector_spec("face"), detector.detector_spec("head")
    assert face.relative_path.startswith("models/deepghs/") and face.relative_path.endswith("/model.onnx")
    assert face.url.startswith("https://huggingface.co/deepghs/") and len(face.sha256) == 64
    assert detector.model_path(face, "root").parent.parent == detector.model_path(head, "root").parent.parent


def test_a_complete_model_file_is_never_downloaded_again(tmp_path):
    spec = detector.DetectorSpec("t", "t", "http://unused", 4, "x", "models/t.onnx", 0.3, 0.5)
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "t.onnx").write_bytes(b"abcd")

    def opener(*_args, **_kwargs):
        raise AssertionError("network used for a file that is already complete")

    assert detector.ensure_model(spec, tmp_path, opener=opener).read_bytes() == b"abcd"


def test_a_download_with_the_wrong_checksum_is_thrown_away(tmp_path):
    spec = detector.DetectorSpec("t", "t", "http://unused", 4, "0" * 64, "models/t.onnx", 0.3, 0.5)

    def opener(*_args, **_kwargs):
        return io.BytesIO(b"abcd")

    with pytest.raises(RuntimeError, match="checksum"):
        detector.ensure_model(spec, tmp_path, opener=opener)
    assert not (tmp_path / "models" / "t.onnx").exists()
    assert not (tmp_path / "models" / "t.onnx.part").exists()
