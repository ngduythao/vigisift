import io
from fractions import Fraction
from itertools import pairwise
from pathlib import Path

import av
import numpy as np
import pytest

from tests.conftest import ROOT
from vigisift.infra.vision.yolo import YoloClipBoxer, detections_from_output, frames
from vigisift.ports.vision import ClipUnreadableError

MODEL = ROOT / "deploy" / "frigate" / "config" / "model_cache" / "yolov9-t-320.onnx"
# A staged clip with two people in view, recorded for the demo (samples/ isn't committed).
DEMO_CLIP = ROOT / "samples" / "demo" / "data" / "clips" / "1797144471.298194-qirp4z.mp4"


def _clip(seconds: float = 1.0, fps: int = 25, start_frame: int = 0) -> bytes:
    buffer = io.BytesIO()
    with av.open(buffer, mode="w", format="mp4") as container:
        stream = container.add_stream("mpeg4", rate=fps)
        stream.width, stream.height, stream.pix_fmt = 64, 48, "yuv420p"
        stream.time_base = Fraction(1, fps)
        for i in range(int(seconds * fps)):
            image = np.full((48, 64, 3), i * 5 % 255, dtype=np.uint8)
            frame = av.VideoFrame.from_ndarray(image, format="rgb24")
            frame.pts = start_frame + i
            container.mux(stream.encode(frame))
        container.mux(stream.encode())
    return buffer.getvalue()


def _output(*candidates: tuple[float, float, float, float, int, float]) -> np.ndarray:
    """YOLO's raw output: (4 + 80) rows, one column per candidate box."""
    out = np.zeros((84, len(candidates)), dtype=np.float32)
    for column, (cx, cy, w, h, cls, score) in enumerate(candidates):
        out[:4, column] = (cx, cy, w, h)
        out[4 + cls, column] = score
    return out


def test_boxes_go_back_from_the_letterboxed_square_to_the_frame() -> None:
    # A 640x480 frame in a 320 square: scale 0.5, 40 rows of padding on top.
    [person] = detections_from_output(_output((160, 160, 64, 120, 0, 0.9)), 640, 480, 0.5, 0, 40)

    assert person.label == "person"
    assert person.box == pytest.approx((256 / 640, 120 / 480, 128 / 640, 240 / 480))


def test_overlapping_guesses_for_one_person_become_one_box() -> None:
    found = detections_from_output(
        _output((160, 160, 64, 120, 0, 0.9), (162, 161, 64, 120, 0, 0.8)), 640, 480, 0.5, 0, 40
    )

    assert [d.score for d in found] == [pytest.approx(0.9)]


def test_only_people_and_bags_down_to_faint_ones() -> None:
    """Faint boxes are kept for the tracker to continue a half-hidden person; noise isn't."""
    chair, faint_person, bag, noise = (56, 0.9), (0, 0.15), (26, 0.35), (0, 0.05)
    found = detections_from_output(
        _output(
            *(
                (100 + i * 50, 100, 20, 20, cls, s)
                for i, (cls, s) in enumerate([chair, faint_person, bag, noise])
            )
        ),
        320,
        320,
        1,
        0,
        0,
    )

    assert sorted((d.label, round(d.score, 2)) for d in found) == [
        ("handbag", 0.35),
        ("person", 0.15),
    ]


def test_frames_are_taken_every_step() -> None:
    times = [f.t for f in frames(_clip(seconds=1, fps=25), step=0.1, size=320)]

    assert len(times) == 10
    assert times[0] == 0
    assert all(0.079 < b - a < 0.121 for a, b in pairwise(times))


def test_frame_times_are_the_players_times() -> None:
    """A video starting after 0 (audio first, a keyframe cut) plays from there in the
    browser too: boxes timed from the first frame would run ahead of the people."""
    first = next(frames(_clip(seconds=1, fps=25, start_frame=12), step=0.1, size=320))

    assert first.t == pytest.approx(12 / 25)


def test_frames_are_shrunk_to_fit_the_model() -> None:
    frame = next(frames(_clip(), step=0.1, size=32))

    assert (frame.width, frame.height) == (64, 48)
    assert frame.rgb.shape == (24, 32, 3)
    assert frame.scale == 0.5


def test_a_long_clip_is_cut_at_max_seconds() -> None:
    times = [f.t for f in frames(_clip(seconds=2), step=0.1, size=320, max_seconds=1)]

    assert max(times) <= 1.0 + 1e-6


def test_something_that_is_not_a_video_says_so() -> None:
    with pytest.raises(ClipUnreadableError):
        list(frames(b"not a video", step=0.1, size=320))


@pytest.mark.skipif(
    not MODEL.exists(), reason="the YOLOv9-t model isn't committed (docs/04-deploy.md)"
)
def test_the_real_model_runs_over_a_clip() -> None:
    clip = YoloClipBoxer(Path(MODEL)).boxes_sync(_clip(seconds=1))

    assert (clip.width, clip.height) == (64, 48)
    assert len(clip.frames) == 10


@pytest.mark.skipif(
    not (MODEL.exists() and DEMO_CLIP.exists()), reason="needs the model and the demo clips"
)
def test_the_real_model_finds_the_people_in_a_demo_clip() -> None:
    """Catches a wrong colour order, scaling or output layout, which flat frames can't."""
    clip = YoloClipBoxer(Path(MODEL)).boxes_sync(DEMO_CLIP.read_bytes())

    people = [b for frame in clip.frames for b in frame.boxes if b.label == "person"]
    assert len(people) > len(clip.frames) / 2
    assert all(0 <= b.box[0] <= 1 and 0 < b.box[2] <= 1 for b in people)
