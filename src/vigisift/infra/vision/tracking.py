"""Track ids over a clip's detections, with ByteTrack (bytetrack.py), one tracker per label."""

import itertools
from collections.abc import Iterable, Mapping

import numpy as np

from vigisift.domain.boxes import ClipBoxes, Detection, FrameBoxes, TrackedBox
from vigisift.infra.vision.bytetrack import BYTETracker

# A lost object is kept this long to be re-found (ByteTrack's default is 1 s; walking behind
# someone in a shop aisle takes longer).
TRACK_BUFFER_SEC = 3.0


def track_clip(
    width: int,
    height: int,
    step: float,
    frames: Iterable[tuple[float, list[Detection]]],
    *,
    track_score: Mapping[str, float],
    min_hits: int = 3,
) -> ClipBoxes:
    """`track_score` per label is ByteTrack's `track_thresh`: below it a detection can only
    continue a track, and a new track needs 0.1 more. Objects shown in fewer than `min_hits`
    frames are dropped as noise."""
    ids = itertools.count(1)
    trackers = {
        label: BYTETracker(
            track_thresh=threshold,
            track_buffer=round(TRACK_BUFFER_SEC * 30),
            frame_rate=1 / step,
            next_id=lambda: next(ids),
        )
        for label, threshold in track_score.items()
    }
    tracked: list[tuple[float, list[TrackedBox]]] = []
    for t, detections in frames:
        shown: list[TrackedBox] = []
        # Every tracker steps every frame, seen or not: its lost-time count is in frames.
        for label, tracker in trackers.items():
            found = [d for d in detections if d.label == label]
            tlbrs = np.array([(x, y, x + w, y + h) for x, y, w, h in (d.box for d in found)])
            scores = np.array([d.score for d in found])
            for track in tracker.update(tlbrs.reshape(-1, 4), scores):
                x1, y1, x2, y2 = (float(v) for v in np.clip(track.tlbr, 0.0, 1.0))
                if x2 > x1 and y2 > y1:
                    box = (x1, y1, x2 - x1, y2 - y1)
                    shown.append(TrackedBox(track.track_id, label, track.score, box))
        tracked.append((t, shown))
    hits: dict[int, int] = {}
    for _, boxes in tracked:
        for b in boxes:
            hits[b.track] = hits.get(b.track, 0) + 1
    return ClipBoxes(
        width,
        height,
        step,
        tuple(
            FrameBoxes(t, tuple(b for b in boxes if hits[b.track] >= min_hits))
            for t, boxes in tracked
        ),
    )
