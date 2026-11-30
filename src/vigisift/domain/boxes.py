"""Object boxes over an alert's clip, so operators can see what the detector saw.

Frigate keeps a box only at a few moments of each tracked object, not for every frame, so
VigiSift runs the same kind of detector over the clip again (infra/vision). This module is
the part that needs no model: following each object from frame to frame (an ID that stays
put) and the JSON the console draws from.
"""

from collections.abc import Iterable
from dataclasses import dataclass, field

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


def iou(a: Box, b: Box) -> float:
    """Overlap of two boxes: shared area over combined area, 0 (apart) to 1 (the same)."""
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    w = min(ax + aw, bx + bw) - max(ax, bx)
    h = min(ay + ah, by + bh) - max(ay, by)
    if w <= 0 or h <= 0:
        return 0.0
    shared = w * h
    return shared / (aw * ah + bw * bh - shared)


@dataclass
class _Track:
    id: int
    label: str
    box: Box
    missed: int = 0
    hits: int = 0


@dataclass
class IouTracker:
    """Give each object an ID that follows it from one analysed frame to the next.

    Greedy matching on overlap is enough here: a frame is analysed every 0.1 s, when a person
    has barely moved. An object unseen for `max_missed` frames in a row is let go; seen again
    later, it gets a new ID.
    """

    min_iou: float = 0.3
    max_missed: int = 5
    _tracks: list[_Track] = field(default_factory=list)
    _next_id: int = 1

    def update(self, seen: Iterable[Detection]) -> list[tuple[int, Detection]]:
        detections = list(seen)
        pairs = sorted(
            (
                (iou(track.box, detection.box), t, d)
                for t, track in enumerate(self._tracks)
                for d, detection in enumerate(detections)
                if track.label == detection.label
            ),
            reverse=True,
        )
        matched: dict[int, int] = {}
        for overlap, t, d in pairs:
            if overlap < self.min_iou:
                break
            if t not in matched and d not in matched.values():
                matched[t] = d
        result: list[tuple[int, Detection]] = []
        for t, track in enumerate(self._tracks):
            if t in matched:
                detection = detections[matched[t]]
                track.box, track.missed = detection.box, 0
                track.hits += 1
                result.append((track.id, detection))
            else:
                track.missed += 1
        self._tracks = [track for track in self._tracks if track.missed <= self.max_missed]
        for d, detection in enumerate(detections):
            if d not in matched.values():
                self._tracks.append(_Track(self._next_id, detection.label, detection.box, hits=1))
                result.append((self._next_id, detection))
                self._next_id += 1
        return result


def track_clip(
    width: int,
    height: int,
    step: float,
    frames: Iterable[tuple[float, list[Detection]]],
    *,
    min_hits: int = 3,
) -> ClipBoxes:
    """Follow objects through the analysed frames.

    Objects seen in fewer than `min_hits` frames are dropped: a box flashing up for a tenth
    of a second is a detector mistake more often than a real object, and only distracts.
    """
    tracker = IouTracker()
    tracked = [(t, tracker.update(detections)) for t, detections in frames]
    hits: dict[int, int] = {}
    for _, pairs in tracked:
        for track_id, _ in pairs:
            hits[track_id] = hits.get(track_id, 0) + 1
    return ClipBoxes(
        width,
        height,
        step,
        tuple(
            FrameBoxes(
                t,
                tuple(
                    TrackedBox(track_id, d.label, d.score, d.box)
                    for track_id, d in pairs
                    if hits[track_id] >= min_hits
                ),
            )
            for t, pairs in tracked
        ),
    )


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
