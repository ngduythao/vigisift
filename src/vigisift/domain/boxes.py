"""Object boxes over an alert's clip, so operators can see what the detector saw.

Frigate keeps a box only at a few moments of each tracked object, not for every frame, so
VigiSift runs the same kind of detector over the clip again and follows each object with
ByteTrack (infra/vision). This module holds the shapes and the JSON the console draws from.
"""

from dataclasses import dataclass

# x, y, width, height, each a fraction of the frame (0..1), so the console can scale them.
Box = tuple[float, float, float, float]


@dataclass(frozen=True)
class Detection:
    label: str
    score: float
    box: Box


@dataclass(frozen=True)
class TrackedBox:
    track: int
    label: str
    score: float
    box: Box


@dataclass(frozen=True)
class FrameBoxes:
    """The boxes at `t` seconds from the start of the clip."""

    t: float
    boxes: tuple[TrackedBox, ...]


@dataclass(frozen=True)
class ClipBoxes:
    width: int
    height: int
    # Seconds between two analysed frames: the console holds a box at most this long.
    step: float
    frames: tuple[FrameBoxes, ...]


def to_json(clip: ClipBoxes) -> dict[str, object]:
    """Compact: a clip analysed at 10 frames a second has hundreds of frames."""
    return {
        "width": clip.width,
        "height": clip.height,
        "step": clip.step,
        "frames": [
            {
                "t": round(frame.t, 3),
                "boxes": [
                    [b.track, b.label, round(b.score, 2), *(round(v, 4) for v in b.box)]
                    for b in frame.boxes
                ],
            }
            for frame in clip.frames
        ],
    }
