"""Track ids over a clip's detections, with ByteTrack (bytetrack.py), one tracker per label."""

from collections.abc import Iterable, Mapping
from statistics import median

import numpy as np

from vigisift.domain.boxes import ClipBoxes, Detection, FrameBoxes, TrackedBox
from vigisift.infra.vision.bytetrack import BYTETracker

# A lost object is kept this long to be re-found (ByteTrack's default is 1 s; walking behind
# someone in a shop aisle takes longer).
TRACK_BUFFER_SEC = 3.0
# Frigate's defaults: detections under `min_score` don't count; `threshold` for a label not set.
MIN_SCORE = 0.5
FRIGATE_THRESHOLD = 0.7


def track_clip(
    width: int,
    height: int,
    step: float,
    frames: Iterable[tuple[float, list[Detection]]],
    *,
    track_score: Mapping[str, float],
    true_positive: Mapping[str, float],
    min_hits: int = 3,
) -> ClipBoxes:
    """`track_score` per label is ByteTrack's `track_thresh`. A track is shown only if it passes
    Frigate's true-positive rule with the label's `true_positive` threshold (`_is_true_positive`)
    and was seen in at least `min_hits` frames. Ids run from 1 per label, over shown tracks."""
    trackers = {
        label: BYTETracker(
            track_thresh=threshold,
            track_buffer=round(TRACK_BUFFER_SEC * 30),
            frame_rate=1 / step,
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

    # Each track's score per frame from its first sighting. As in Frigate, unseen frames and
    # detections under its `min_score` count as 0.
    history: dict[tuple[str, int], list[float]] = {}
    for _, boxes in tracked:
        here = {(b.label, b.track): b.score if b.score >= MIN_SCORE else 0.0 for b in boxes}
        for key, past in history.items():
            past.append(here.pop(key, 0.0))
        history.update((key, [score]) for key, score in here.items())
    shown_keys = [
        key
        for key, scores in history.items()  # in order of first sighting
        if sum(1 for s in scores if s > 0) >= min_hits
        and _is_true_positive(scores, true_positive.get(key[0], FRIGATE_THRESHOLD), min_hits)
    ]
    # Numbered again over what is shown, so the numbers run 1, 2, 3 with no gaps.
    number: dict[tuple[str, int], int] = {}
    for label, track_id in shown_keys:
        number[(label, track_id)] = 1 + sum(1 for other, _ in number if other == label)
    return ClipBoxes(
        width,
        height,
        step,
        tuple(
            FrameBoxes(
                t,
                tuple(
                    TrackedBox(number[(b.label, b.track)], b.label, b.score, b.box)
                    for b in boxes
                    if (b.label, b.track) in number
                ),
            )
            for t, boxes in tracked
        ),
    )


def _is_true_positive(scores: list[float], threshold: float, first: int) -> bool:
    """Frigate's rule (frigate/track/tracked_object.py): an object is real once the median of
    its last 10 scores reaches the label's threshold. Frigate judges only initialised objects,
    so the first window already holds `first` scores. Offline, the whole track is then shown."""
    return any(
        median(scores[max(0, i - 9) : i + 1]) >= threshold for i in range(first - 1, len(scores))
    )
