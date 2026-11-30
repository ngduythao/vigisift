"""Object boxes over an alert's clip, so operators can see what the detector saw.

Frigate keeps a box only at a few moments of each tracked object, not for every frame, so
VigiSift runs the same kind of detector over the clip again (infra/vision). This module is
the part that needs no model: following each object from frame to frame (an ID that stays
put) and the JSON the console draws from.
"""

from collections.abc import Iterable, Mapping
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


# A box's centre and size, for predicting where an object went while it was hidden.
def _centre(box: Box) -> tuple[float, float]:
    x, y, w, h = box
    return x + w / 2, y + h / 2


@dataclass
class _Track:
    id: int
    label: str
    box: Box
    # How far the centre moves per analysed frame, smoothed: where to look for the object
    # after it has been hidden for a few frames.
    velocity: tuple[float, float] = (0.0, 0.0)
    missed: int = 0
    hits: int = 0

    def predicted(self) -> Box:
        """Where the box should be now, `missed` frames after it was last seen.

        The motion is followed for a few frames only: people stop and turn behind whoever
        hides them, and a guess carried on for seconds drifts onto someone else.
        """
        x, y, w, h = self.box
        steps = min(self.missed + 1, _MAX_PREDICTED_STEPS)
        return (x + self.velocity[0] * steps, y + self.velocity[1] * steps, w, h)

    def see(self, box: Box) -> None:
        old, new = _centre(self.box), _centre(box)
        steps = self.missed + 1
        moved = ((new[0] - old[0]) / steps, (new[1] - old[1]) / steps)
        # Smoothed: one jumpy detection mustn't throw the prediction off.
        self.velocity = (
            _SMOOTHING * self.velocity[0] + (1 - _SMOOTHING) * moved[0],
            _SMOOTHING * self.velocity[1] + (1 - _SMOOTHING) * moved[1],
        )
        self.box, self.missed = box, 0
        self.hits += 1


_SMOOTHING = 0.6
_MAX_PREDICTED_STEPS = 5
# A new track isn't started for a box lying almost wholly inside one already followed this
# frame: that's part of the same person (an upper body seen over someone in front of them).
_CONTAINED = 0.8


def _alike(a: Box, b: Box) -> float:
    """1 for boxes of the same height, falling towards 0 as one gets taller than the other."""
    return min(a[3], b[3]) / max(a[3], b[3]) if max(a[3], b[3]) > 0 else 0.0


def _inside(inner: Box, outer: Box) -> float:
    """The share of `inner`'s area that lies inside `outer`."""
    ix, iy, iw, ih = inner
    ox, oy, ow, oh = outer
    w = min(ix + iw, ox + ow) - max(ix, ox)
    h = min(iy + ih, oy + oh) - max(iy, oy)
    if w <= 0 or h <= 0 or iw * ih == 0:
        return 0.0
    return (w * h) / (iw * ih)


@dataclass
class IouTracker:
    """Give each object an ID that follows it from one analysed frame to the next.

    Matching is by overlap with where each object is PREDICTED to be (its last box moved
    along its recent velocity), in three passes, in the manner of ByteTrack:

    1. Confident detections (`start_score` or more) against every track, seen or hidden.
    2. Faint detections against tracks seen in the previous frame. A person half hidden
       behind another scores low; their faint box keeps the track alive, but a faint box
       never starts a track of its own (that's where false boxes come from).
    3. Confident detections still unmatched against hidden tracks, by distance instead of
       overlap: someone who walked on behind a shelf or another person comes out where they
       were heading, which a box held still at its last place no longer overlaps.

    An object hidden for `max_missed` frames in a row is let go; seen later, it gets a new ID.
    """

    min_iou: float = 0.2
    # Faint boxes continue a track only if they overlap its prediction clearly.
    faint_min_iou: float = 0.5
    # 3 seconds at 10 analysed frames a second: long enough to walk behind someone.
    max_missed: int = 30
    start_score: Mapping[str, float] | None = None
    _tracks: list[_Track] = field(default_factory=list)
    _next_id: int = 1

    def update(self, seen: Iterable[Detection]) -> list[tuple[int, Detection]]:
        detections = list(seen)
        confident = [d for d, det in enumerate(detections) if self._confident(det)]
        faint = [d for d in range(len(detections)) if d not in set(confident)]
        matched: dict[int, int] = {}  # track index -> detection index

        everyone = list(range(len(self._tracks)))
        self._match_by_overlap(detections, everyone, confident, self.min_iou, matched)
        just_seen = [t for t in everyone if t not in matched and self._tracks[t].missed == 0]
        self._match_by_overlap(detections, just_seen, faint, self.faint_min_iou, matched)
        hidden = [t for t in everyone if t not in matched and self._tracks[t].missed > 0]
        self._match_by_distance(detections, hidden, confident, matched)

        result: list[tuple[int, Detection]] = []
        for t, track in enumerate(self._tracks):
            if t in matched:
                detection = detections[matched[t]]
                track.see(detection.box)
                result.append((track.id, detection))
            else:
                track.missed += 1
        self._tracks = [track for track in self._tracks if track.missed <= self.max_missed]
        used = set(matched.values())
        followed = [detections[d] for d in used]
        for d in confident:
            if d not in used:
                detection = detections[d]
                if any(
                    other.label == detection.label
                    and _inside(detection.box, other.box) >= _CONTAINED
                    for other in followed
                ):
                    continue
                self._tracks.append(_Track(self._next_id, detection.label, detection.box, hits=1))
                result.append((self._next_id, detection))
                self._next_id += 1
        return result

    def _confident(self, detection: Detection) -> bool:
        if self.start_score is None:
            return True
        return detection.score >= self.start_score.get(detection.label, 1.0)

    def _match_by_overlap(
        self,
        detections: list[Detection],
        tracks: list[int],
        candidates: list[int],
        min_iou: float,
        matched: dict[int, int],
    ) -> None:
        """The pairing with the most overlap in total (not greedily, pair by pair: greedy lets
        one strong overlap take a box another track needed, which swaps IDs as people cross)."""
        used = set(matched.values())
        free = [d for d in candidates if d not in used]
        overlap = [
            [
                iou(self._tracks[t].predicted(), detections[d].box)
                if self._tracks[t].label == detections[d].label
                else 0.0
                for d in free
            ]
            for t in tracks
        ]
        # Paired by overlap weighted by how alike the heights are: when one person stands
        # right in front of another their boxes overlap almost equally, and height is what
        # still tells them apart (a person's height on screen changes slowly).
        weighted = [
            [
                value * _alike(self._tracks[t].box, detections[d].box)
                for value, d in zip(row, free, strict=True)
            ]
            for row, t in zip(overlap, tracks, strict=True)
        ]
        for row, column in best_pairs(weighted):
            if overlap[row][column] >= min_iou:
                matched[tracks[row]] = free[column]

    def _match_by_distance(
        self,
        detections: list[Detection],
        tracks: list[int],
        candidates: list[int],
        matched: dict[int, int],
    ) -> None:
        """Hidden tracks to confident boxes whose centre is near the prediction and whose size
        is alike. The gate widens the longer the object has been hidden, up to a box height."""
        used = set(matched.values())
        pairs = []
        for t in tracks:
            track = self._tracks[t]
            px, py, pw, ph = track.predicted()
            cx, cy = px + pw / 2, py + ph / 2
            gate = min(0.3 + 0.05 * track.missed, 1.0) * max(pw, ph)
            for d in candidates:
                box = detections[d].box
                if d in used or track.label != detections[d].label:
                    continue
                size = (box[2] * box[3]) / (pw * ph) if pw * ph else 0.0
                if not 0.5 <= size <= 2.0:
                    continue
                dx, dy = _centre(box)
                distance = ((dx - cx) ** 2 + (dy - cy) ** 2) ** 0.5
                if distance <= gate:
                    pairs.append((distance, t, d))
        for _, t, d in sorted(pairs):
            if t not in matched and d not in used:
                matched[t] = d
                used.add(d)


def best_pairs(score: list[list[float]]) -> list[tuple[int, int]]:
    """Rows paired to columns so the total score is highest (the Hungarian method, O(n³)).

    Each row and column is used at most once; pairs scoring 0 are left out.
    """
    rows = len(score)
    columns = len(score[0]) if rows else 0
    if not rows or not columns:
        return []
    size = max(rows, columns)
    top = max(max(row) for row in score)
    # Minimise cost = top - score on a square matrix padded with "no pair" (cost top).
    cost = [
        [top - score[r][c] if r < rows and c < columns else top for c in range(size)]
        for r in range(size)
    ]
    infinity = float("inf")
    u = [0.0] * (size + 1)
    v = [0.0] * (size + 1)
    owner = [0] * (size + 1)  # column -> row (1-based), 0 = free
    way = [0] * (size + 1)
    for r in range(1, size + 1):
        owner[0] = r
        column = 0
        least = [infinity] * (size + 1)
        done = [False] * (size + 1)
        while True:
            done[column] = True
            row, delta, next_column = owner[column], infinity, 0
            for c in range(1, size + 1):
                if done[c]:
                    continue
                reduced = cost[row - 1][c - 1] - u[row] - v[c]
                if reduced < least[c]:
                    least[c], way[c] = reduced, column
                if least[c] < delta:
                    delta, next_column = least[c], c
            for c in range(size + 1):
                if done[c]:
                    u[owner[c]] += delta
                    v[c] -= delta
                else:
                    least[c] -= delta
            column = next_column
            if owner[column] == 0:
                break
        while column:
            previous = way[column]
            owner[column] = owner[previous]
            column = previous
    return [
        (owner[c] - 1, c - 1)
        for c in range(1, size + 1)
        if owner[c] and owner[c] - 1 < rows and c - 1 < columns and score[owner[c] - 1][c - 1] > 0
    ]


def _fill_gaps(
    tracked: list[tuple[float, list[tuple[int, Detection]]]], max_gap: int
) -> list[tuple[float, list[tuple[int, Detection]]]]:
    """Draw a briefly hidden object where it most likely was: a box slid between the frames
    before and after a gap of at most `max_gap` frames, so its box doesn't blink out while
    someone walks past it. Longer gaps stay empty: the console shows only what was seen."""
    last_seen: dict[int, tuple[int, Detection]] = {}
    filled: list[list[tuple[int, Detection]]] = [list(pairs) for _, pairs in tracked]
    for index, (_, pairs) in enumerate(tracked):
        for track_id, detection in pairs:
            previous = last_seen.get(track_id)
            if previous is not None and 1 < index - previous[0] <= max_gap + 1:
                start, before = previous
                for between in range(start + 1, index):
                    k = (between - start) / (index - start)
                    box = tuple(
                        a + (b - a) * k for a, b in zip(before.box, detection.box, strict=True)
                    )
                    # The lower of the two scores: a guess is no surer than what it spans.
                    guess = Detection(
                        detection.label,
                        min(before.score, detection.score),
                        (box[0], box[1], box[2], box[3]),
                    )
                    filled[between].append((track_id, guess))
            last_seen[track_id] = (index, detection)
    return [(t, pairs) for (t, _), pairs in zip(tracked, filled, strict=True)]


def track_clip(
    width: int,
    height: int,
    step: float,
    frames: Iterable[tuple[float, list[Detection]]],
    *,
    min_hits: int = 3,
    start_score: Mapping[str, float] | None = None,
    fill_gap_sec: float = 1.0,
) -> ClipBoxes:
    """Follow objects through the analysed frames.

    `start_score` per label: below it a detection can only continue a track (see
    `IouTracker`); None lets every detection start one. Objects seen in fewer than `min_hits`
    frames are dropped: a box flashing up for a tenth of a second is a detector mistake more
    often than a real object, and only distracts.
    """
    tracker = IouTracker(start_score=start_score)
    tracked = [(t, tracker.update(detections)) for t, detections in frames]
    # Counted before the gaps are filled: only frames where the object was really seen.
    hits: dict[int, int] = {}
    for _, pairs in tracked:
        for track_id, _ in pairs:
            hits[track_id] = hits.get(track_id, 0) + 1
    tracked = _fill_gaps(tracked, max(round(fill_gap_sec / step), 0))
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
