"""Label-free prediction on a JPEG using one frozen ONNX model and its thresholds."""
import argparse
import hashlib
import io
import json
from pathlib import Path
import time

import numpy as np
import onnxruntime as ort
from PIL import Image

SIZE = (192, 480)


def sha(blob):
    return hashlib.sha256(blob).hexdigest()


def prepare(jpeg):
    with Image.open(io.BytesIO(jpeg)) as im:
        if im.format != "JPEG" or im.width * im.height > 20_000_000:
            raise ValueError("expected a JPEG of at most 20 megapixels")
        original_size = im.size
        pixels = np.asarray(im.convert("L").resize(SIZE, Image.Resampling.BILINEAR), dtype=np.uint8)
    return pixels, original_size


def tensor(pixels):
    return (pixels.astype(np.float32) * (1.0 / 127.5) - 1.0)[None, None]


def image_score(probability):
    # Local evidence from a thin crack occupies only a few dozen pixels.
    flat = probability.ravel()
    return float(np.partition(flat, -32)[-32:].mean())


def binary_mask(probability, threshold, original_size, keep):
    if not keep:
        return Image.new("L", original_size, 0)
    enlarged = Image.fromarray(probability).resize(original_size, Image.Resampling.BILINEAR)
    return Image.fromarray((np.asarray(enlarged) >= threshold).astype(np.uint8) * 255)


def make_session(path, threads):
    if threads < 1:
        raise ValueError("thread count must be positive")
    config = ort.SessionOptions()
    config.intra_op_num_threads = threads
    config.inter_op_num_threads = 1
    config.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    return ort.InferenceSession(str(path), sess_options=config, providers=["CPUExecutionProvider"])


class Predictor:
    """One immutable, reusable ONNX Runtime CPU session. No dataset access."""

    def __init__(self, model_dir, threads=2):
        model_dir = Path(model_dir)
        self.settings = json.loads((model_dir / "model.json").read_bytes())
        model = model_dir / "model.onnx"
        if sha(model.read_bytes()) != self.settings["onnx_sha256"] or self.settings["input_size_wh"] != list(SIZE):
            raise ValueError("model hash or preprocessing dimensions do not match model.json")
        self.session = make_session(model, threads)

    def predict_with_mask(self, jpeg):
        start = time.perf_counter()
        pixels, size = prepare(jpeg)
        probability = self.session.run(["probability"], {"image": tensor(pixels)})[0][0, 0]
        score = image_score(probability)
        is_ng = score >= self.settings["score_threshold"]
        mask = binary_mask(probability, self.settings["pixel_threshold"], size, is_ng)
        bbox = mask.getbbox()
        result = dict(predicted_verdict="NG" if is_ng else "OK", score=score,
                      predicted_bbox=list(bbox) if bbox else None, model_version=self.settings["model_version"],
                      source_sha256=sha(jpeg), latency_ms=round((time.perf_counter()-start)*1000, 4))
        return result, mask

    def predict(self, jpeg):
        return self.predict_with_mask(jpeg)[0]


class RoutedPredictor:
    """Use the held-out model for known JPEGs and fold 1 for new uploads."""

    def __init__(self, directory, threads=2):
        directory = Path(directory)
        routing = json.loads((directory / "model-routing.json").read_bytes())
        self.known = routing["known_jpeg_fold"]
        self.default = routing["default_fold"]
        self.models = {fold: Predictor(directory / f"fold-{fold}", threads)
                       for fold in set(self.known.values()) | {self.default}}

    def predict_with_mask(self, jpeg):
        fold = self.known.get(sha(jpeg), self.default)
        result, mask = self.models[fold].predict_with_mask(jpeg)
        return {**result, "fold": fold}, mask

    def predict(self, jpeg):
        return self.predict_with_mask(jpeg)[0]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_dir", type=Path)
    parser.add_argument("jpeg", type=Path)
    parser.add_argument("--mask", type=Path)
    parser.add_argument("--threads", type=int, default=2)
    args = parser.parse_args()
    model_type = RoutedPredictor if (args.model_dir / "model-routing.json").is_file() else Predictor
    result, mask = model_type(args.model_dir, args.threads).predict_with_mask(args.jpeg.read_bytes())
    if args.mask:
        mask.save(args.mask)
    print(json.dumps(result, ensure_ascii=False))

