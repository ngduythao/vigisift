"""Boxes over a clip from YOLOv9-t, the ONNX model Frigate's own detector can run.

One model file serves both, so the boxes in the console come from the same kind of detector
that raised the alert. The detector still runs again here: Frigate keeps no box for every
frame, so what is drawn can differ a little from what Frigate saw live.
"""

import asyncio
import io
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

# ONNX Runtime sends usage telemetry to Microsoft unless this is set before it loads (the
# Dockerfile sets it too). A CCTV system's servers have no business phoning home, even with
# nothing about the footage in it.
os.environ.setdefault("ORT_DISABLE_TELEMETRY", "1")

import av
import numpy as np
import onnxruntime as ort

from vigisift.domain.boxes import ClipBoxes, Detection
from vigisift.infra.vision.tracking import track_clip
from vigisift.ports.vision import ClipUnreadableError

ort.disable_telemetry_events()

# COCO-80 class index → label, for the objects that matter at a shop counter: people, and
# the bags goods disappear into. Everything else (chairs, bottles, ...) would only clutter.
LABELS = {0: "person", 24: "backpack", 26: "handbag", 28: "suitcase"}
# ByteTrack's `track_thresh` per label (infra/vision/tracking.py): above it a detection is
# confident, and a new track needs 0.1 more. Bags score lower than people (docs/03-eval.md
# run 15), so they get a lower bar.
TRACK_SCORE = {"person": 0.4, "backpack": 0.3, "handbag": 0.3, "suitcase": 0.3}
# Fainter boxes, down to ByteTrack's 0.1, only continue tracks: a half-hidden person keeps a box.
FAINT_SCORE = 0.1
# Frigate's per-label `threshold` for its true-positive rule (default 0.7). People at 0.6: on the
# demo clips 0.7 hid a real person (0.61) while every false track stayed under 0.55.
TRUE_POSITIVE = {"person": 0.6, "backpack": 0.7, "handbag": 0.7, "suitcase": 0.7}
NMS_IOU = 0.45
_PAD = 114  # the grey YOLO is trained to see as "no image" around a letterboxed frame


@dataclass(frozen=True)
class Frame:
    """A frame shrunk to fit the model, with what's needed to map boxes back onto it."""

    t: float
    rgb: np.ndarray
    width: int
    height: int
    scale: float


def fit(width: int, height: int, size: int) -> tuple[int, int, float]:
    """The size a frame shrinks to so its longer side fits `size`, keeping people's shape."""
    scale = min(size / width, size / height)
    return max(round(width * scale), 1), max(round(height * scale), 1), scale


def pad(rgb: np.ndarray, size: int) -> tuple[np.ndarray, int, int]:
    """Centre the shrunk frame on a `size` square of grey."""
    height, width = rgb.shape[:2]
    canvas = np.full((size, size, 3), _PAD, dtype=np.uint8)
    left, top = (size - width) // 2, (size - height) // 2
    canvas[top : top + height, left : left + width] = rgb
    return canvas, left, top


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
        mask = (classes == index) & (scores >= FAINT_SCORE)
        if not mask.any():
            continue
        cx, cy, w, h = rows[mask, :4].T
        boxes = np.stack(
            [(cx - w / 2 - left) / scale, (cy - h / 2 - top) / scale, w / scale, h / scale],
            axis=1,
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


def frames(
    clip: bytes, step: float, size: int, *, threads: int = 2, max_seconds: float = 600
) -> Iterator[Frame]:
    """About one frame every `step` seconds, shrunk to fit a `size` square.

    Times are the frame's own presentation time, the same clock as the browser's
    `video.currentTime`, so a clip whose video starts after 0 (audio first, a cut on a
    keyframe) still lines up. Frames past `max_seconds` of video are left out.
    """
    try:
        with av.open(io.BytesIO(clip), mode="r") as container:
            stream = container.streams.video[0]
            stream.thread_type = "AUTO"
            # By default the decoder takes every core; the api needs them for requests.
            stream.codec_context.thread_count = threads
            first: float | None = None
            due = 0.0
            for frame in container.decode(stream):
                if frame.time is None:
                    continue
                t = max(frame.time, 0.0)
                first = t if first is None else first
                if t - first > max_seconds:
                    return
                if t + 1e-6 < due:
                    continue
                # On a fixed beat, not `t + step`: at 25 fps that would keep a frame
                # every 0.12 s instead of every 0.1.
                while due <= t + 1e-6:
                    due += step
                width, height, scale = fit(frame.width, frame.height, size)
                # Shrunk by the decoder's scaler (area averaging): cheaper than converting
                # a 4K frame to RGB first, and without the jagged edges of skipping pixels.
                small = frame.reformat(
                    width=width, height=height, format="rgb24", interpolation="AREA"
                )
                yield Frame(t, small.to_ndarray(), frame.width, frame.height, scale)
    except (av.error.FFmpegError, IndexError) as error:
        raise ClipUnreadableError(type(error).__name__) from error


class YoloClipBoxer:
    def __init__(
        self,
        model_path: str | Path,
        *,
        fps: float = 10,
        threads: int = 2,
        max_seconds: float = 600,
    ) -> None:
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
        self._threads = threads
        self._max_seconds = max_seconds
        # One clip at a time on its own thread, not asyncio's shared pool: that pool also
        # resolves host names and checks passwords at sign-in, which must not wait behind
        # a queue of clips.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="boxes")

    def detect(self, frame: Frame) -> list[Detection]:
        canvas, left, top = pad(frame.rgb, self._size)
        tensor = canvas.transpose(2, 0, 1)[None].astype(np.float32) / 255
        (output,) = self._session.run(None, {self._input: tensor})
        return detections_from_output(output[0], frame.width, frame.height, frame.scale, left, top)

    def boxes_sync(self, clip: bytes) -> ClipBoxes:
        size = (0, 0)
        analysed: list[tuple[float, list[Detection]]] = []
        for frame in frames(
            clip, self._step, self._size, threads=self._threads, max_seconds=self._max_seconds
        ):
            size = (frame.width, frame.height)
            analysed.append((frame.t, self.detect(frame)))
        if not analysed:
            raise ClipUnreadableError("no frames")
        return track_clip(
            *size, self._step, analysed, track_score=TRACK_SCORE, true_positive=TRUE_POSITIVE
        )

    async def boxes(self, clip: bytes) -> ClipBoxes:
        return await asyncio.get_running_loop().run_in_executor(
            self._executor, self.boxes_sync, clip
        )

    def close(self) -> None:
        self._executor.shutdown(wait=False, cancel_futures=True)
