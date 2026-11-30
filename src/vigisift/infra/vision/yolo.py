"""Boxes over a clip from YOLOv9-t, the ONNX model Frigate's own detector can run.

One model file serves both, so the boxes in the console come from the same kind of detector
that raised the alert. The detector still runs again here: Frigate keeps no box for every
frame, so what is drawn can differ a little from what Frigate saw live.
"""

import asyncio
import io
import os
import threading
from collections.abc import Iterator
from pathlib import Path

# ONNX Runtime sends usage telemetry to Microsoft unless this is set before it loads (the
# Dockerfile sets it too). A CCTV system's servers have no business phoning home, even with
# nothing about the footage in it.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")

import av
import numpy as np
import onnxruntime as ort

from vigisift.domain.boxes import ClipBoxes, Detection, track_clip
from vigisift.ports.vision import ClipUnreadableError

ort.disable_telemetry_events()

# COCO-80 class index → label, for the objects that matter at a shop counter: people, and
# the bags goods disappear into. Everything else (chairs, bottles, ...) would only clutter.
LABELS = {0: "person", 24: "backpack", 26: "handbag", 28: "suitcase"}
# Bags score lower than people (docs/03-eval.md run 15), so they get a lower bar.
MIN_SCORE = {"person": 0.4, "backpack": 0.3, "handbag": 0.3, "suitcase": 0.3}
NMS_IOU = 0.45
_PAD = 114  # the grey YOLO is trained to see as "no image" around a letterboxed frame


def _letterbox(rgb: np.ndarray, size: int) -> tuple[np.ndarray, float, int, int]:
    """Shrink the frame to fit `size`, padding the rest, so people keep their shape."""
    height, width = rgb.shape[:2]
    scale = min(size / width, size / height)
    new_w, new_h = round(width * scale), round(height * scale)
    rows = np.minimum((np.arange(new_h) / scale).astype(int), height - 1)
    cols = np.minimum((np.arange(new_w) / scale).astype(int), width - 1)
    canvas = np.full((size, size, 3), _PAD, dtype=np.uint8)
    left, top = (size - new_w) // 2, (size - new_h) // 2
    canvas[top : top + new_h, left : left + new_w] = rgb[rows][:, cols]
    return canvas, scale, left, top


def _nms(boxes: np.ndarray, scores: np.ndarray, threshold: float) -> list[int]:
    """Indexes of the boxes to keep: the best of each group overlapping more than `threshold`."""
    x1, y1 = boxes[:, 0], boxes[:, 1]
    x2, y2 = x1 + boxes[:, 2], y1 + boxes[:, 3]
    areas = boxes[:, 2] * boxes[:, 3]
    order = scores.argsort()[::-1]
    keep: list[int] = []
    while order.size:
        best, rest = order[0], order[1:]
        keep.append(int(best))
        w = np.clip(np.minimum(x2[best], x2[rest]) - np.maximum(x1[best], x1[rest]), 0, None)
        h = np.clip(np.minimum(y2[best], y2[rest]) - np.maximum(y1[best], y1[rest]), 0, None)
        shared = w * h
        order = rest[shared / (areas[best] + areas[rest] - shared) <= threshold]
    return keep


def detections_from_output(
    output: np.ndarray, width: int, height: int, scale: float, left: int, top: int
) -> list[Detection]:
    """Turn YOLO's raw output, (4 + 80 classes) x candidates, into boxes on the frame."""
    rows = output.T  # candidates x (cx, cy, w, h, 80 class scores)
    classes = rows[:, 4:].argmax(axis=1)
    scores = rows[np.arange(len(rows)), 4 + classes]
    found: list[Detection] = []
    for index, label in LABELS.items():
        mask = (classes == index) & (scores >= MIN_SCORE[label])
        if not mask.any():
            continue
        cx, cy, w, h = rows[mask, :4].T
        boxes = np.stack(
            [(cx - w / 2 - left) / scale, (cy - h / 2 - top) / scale, w / scale, h / scale], axis=1
        )
        for i in _nms(boxes, scores[mask], NMS_IOU):
            x, y, bw, bh = (float(v) for v in boxes[i])
            x0, y0 = max(x, 0.0), max(y, 0.0)
            x1, y1 = min(x + bw, float(width)), min(y + bh, float(height))
            if x1 > x0 and y1 > y0:
                found.append(
                    Detection(
                        label,
                        float(scores[mask][i]),
                        (x0 / width, y0 / height, (x1 - x0) / width, (y1 - y0) / height),
                    )
                )
    return found


def frames(clip: bytes, step: float) -> Iterator[tuple[float, np.ndarray]]:
    """About one frame every `step` seconds, timed from the first frame."""
    try:
        with av.open(io.BytesIO(clip), mode="r") as container:
            stream = container.streams.video[0]
            stream.thread_type = "AUTO"
            start: float | None = None
            due = 0.0
            for frame in container.decode(stream):
                if frame.time is None:
                    continue
                start = frame.time if start is None else start
                t = frame.time - start
                if t + 1e-6 >= due:
                    # On a fixed beat, not `t + step`: at 25 fps that would keep a frame
                    # every 0.12 s instead of every 0.1.
                    while due <= t + 1e-6:
                        due += step
                    yield t, frame.to_ndarray(format="rgb24")
    except (av.error.FFmpegError, IndexError) as error:
        raise ClipUnreadableError(type(error).__name__) from error


class YoloClipBoxer:
    def __init__(self, model_path: str | Path, *, fps: float = 10, threads: int = 2) -> None:
        options = ort.SessionOptions()
        # The api serves requests on the same CPU: leave it most of the cores.
        options.intra_op_num_threads = threads
        self._session = ort.InferenceSession(
            str(model_path), options, providers=["CPUExecutionProvider"]
        )
        model_input = self._session.get_inputs()[0]
        self._input = model_input.name
        self._size = int(model_input.shape[2])
        self._step = 1 / fps
        # One clip at a time: two operators opening alerts at once queue instead of each
        # getting half the CPU (and the api staying slow twice as long).
        self._lock = threading.Lock()

    def detect(self, rgb: np.ndarray) -> list[Detection]:
        height, width = rgb.shape[:2]
        canvas, scale, left, top = _letterbox(rgb, self._size)
        tensor = (canvas.transpose(2, 0, 1)[None].astype(np.float32)) / 255
        (output,) = self._session.run(None, {self._input: tensor})
        return detections_from_output(output[0], width, height, scale, left, top)

    def boxes_sync(self, clip: bytes) -> ClipBoxes:
        with self._lock:
            size = (0, 0)
            analysed: list[tuple[float, list[Detection]]] = []
            for t, rgb in frames(clip, self._step):
                size = (rgb.shape[1], rgb.shape[0])
                analysed.append((t, self.detect(rgb)))
        if not analysed:
            raise ClipUnreadableError("no frames")
        return track_clip(*size, self._step, analysed)

    async def boxes(self, clip: bytes) -> ClipBoxes:
        return await asyncio.to_thread(self.boxes_sync, clip)
