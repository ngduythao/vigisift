import numpy as np

from vigisift.domain.boxes import ClipBoxes, Detection
from vigisift.infra.vision.bytetrack import ious, linear_assignment
from vigisift.infra.vision.tracking import track_clip

START = {"person": 0.4, "backpack": 0.3}
REAL = {"person": 0.6, "backpack": 0.7}
Frames = list[tuple[float, list[Detection]]]


def _person(x: float, score: float = 0.9, y: float = 0.1, h: float = 0.6) -> Detection:
    return Detection("person", score, (x, y, 0.2, h))


def _clip(frames: Frames) -> ClipBoxes:
    return track_clip(640, 480, 0.1, frames, track_score=START, true_positive=REAL)


def _ids(frames: Frames) -> list[set[int]]:
    clip = _clip(frames)
    return [{b.track for b in frame.boxes} for frame in clip.frames]


def _walk(step: int) -> Detection:
    return _person(0.05 + step * 0.01)


def test_someone_hidden_for_two_seconds_keeps_their_id() -> None:
    """The bug that started this: a person walked behind another and came back as a new #."""
    frames = [(s / 10, [] if 20 <= s < 40 else [_walk(s)]) for s in range(60)]

    seen = _ids(frames)

    assert set().union(*seen) == {1}
    assert seen[45] == {1}


def test_someone_who_stops_while_hidden_keeps_their_id() -> None:
    """OC-SORT's recovery: re-found at their last seen box, not where the prediction drifted."""
    frames = [(s / 10, [_person(0.05 + s * 0.02)]) for s in range(10)]
    frames += [(s / 10, []) for s in range(10, 18)]
    frames += [(s / 10, [_person(0.05 + 9 * 0.02)]) for s in range(18, 25)]

    assert set().union(*_ids(frames)) == {1}


def test_two_people_crossing_keep_their_own_ids() -> None:
    frames: Frames = []
    for s in range(30):
        left, right = _person(0.1 + s * 0.02), _person(0.7 - s * 0.02)
        # While they pass, the one behind is hidden.
        frames.append((s / 10, [left] if 12 <= s <= 17 else [left, right]))
    clip = track_clip(640, 480, 0.1, frames, track_score=START, true_positive=REAL)

    def ids_by_side(index: int) -> list[int]:
        return [b.track for b in sorted(clip.frames[index].boxes, key=lambda b: b.box[0])]

    assert ids_by_side(5) == [1, 2]
    assert ids_by_side(29) == [2, 1], "they swapped sides, not ids"


def test_a_faint_box_continues_a_person_but_never_starts_one() -> None:
    frames = [(s / 10, [_person(0.1, 0.9 if s < 5 else 0.2), _person(0.6, 0.2)]) for s in range(15)]

    seen = _ids(frames)

    assert all(ids == {1} for ids in seen[2:]), "half hidden kept its box; faint noise none"


def test_each_label_is_numbered_on_its_own() -> None:
    bag = Detection("backpack", 0.8, (0.1, 0.4, 0.1, 0.1))
    frames = [(s / 10, [_person(0.1), _person(0.6), bag]) for s in range(5)]

    clip = track_clip(640, 480, 0.1, frames, track_score=START, true_positive=REAL)

    assert sorted((b.label, b.track) for b in clip.frames[-1].boxes) == [
        ("backpack", 1),
        ("person", 1),
        ("person", 2),
    ]


def test_a_track_that_never_scores_like_a_real_object_is_hidden() -> None:
    """Frigate's rule: a dark patch of hair seen as a bag at 0.4-0.5 isn't drawn."""
    hair = Detection("backpack", 0.45, (0.2, 0.2, 0.1, 0.1))
    frames = [(s / 10, [_person(0.1), hair]) for s in range(20)]

    seen = {(b.label, b.track) for frame in _clip(frames).frames for b in frame.boxes}

    assert seen == {("person", 1)}


def test_someone_hidden_longer_than_the_buffer_comes_back_new() -> None:
    frames = [(s / 10, [] if 10 <= s < 45 else [_person(0.1)]) for s in range(50)]

    assert set().union(*_ids(frames)) == {1, 2}


def test_a_box_seen_for_a_moment_is_dropped() -> None:
    """Two frames: past ByteTrack's own confirmation, stopped by `min_hits`."""
    flash = (2, 3)
    frames = [(s / 10, [_person(0.1)] + ([_person(0.7)] if s in flash else [])) for s in range(6)]

    assert set().union(*_ids(frames)) == {1}


def test_frames_without_detections_are_fine() -> None:
    assert _ids([(s / 10, []) for s in range(5)]) == [set()] * 5


def test_iou_and_assignment_edge_cases() -> None:
    assert ious([], []).shape == (0, 0)
    box = np.array([0.0, 0.0, 1.0, 1.0])
    assert ious([box], [np.array([2.0, 2.0, 3.0, 3.0])])[0, 0] == 0
    assert ious([box], [np.array([0.5, 0.0, 1.5, 1.0])])[0, 0] == 1 / 3
    assert linear_assignment(np.zeros((0, 3)), 0.5) == ([], [], [0, 1, 2])
    matches, unmatched_rows, unmatched_columns = linear_assignment(
        np.array([[0.1, 0.9], [0.9, 0.95]]), 0.5
    )
    assert (matches, unmatched_rows, unmatched_columns) == ([(0, 0)], [1], [1])


def test_numbers_run_without_gaps_over_what_is_shown() -> None:
    weak = _person(0.6, score=0.45)  # tracked first, never real enough to show
    frames = [(s / 10, [weak] + ([_person(0.1)] if s >= 2 else [])) for s in range(20)]

    seen = {b.track for frame in _clip(frames).frames for b in frame.boxes}

    assert seen == {1}


def test_a_flickering_box_counts_its_missing_frames_as_zero() -> None:
    """Unsure at first (0.55), then seen one frame in three at 0.9: with misses as 0, as Frigate
    counts them, the median of 10 never reaches 0.6; skipping misses it would reach 0.9."""
    frames = [(s / 10, [_person(0.1, 0.55)]) for s in range(3)]
    frames += [(s / 10, [_person(0.1)] if s % 3 == 0 else []) for s in range(3, 30)]

    assert set().union(*_ids(frames)) == set()


def test_ids_do_not_depend_on_the_process() -> None:
    """Two people first seen in the same frame are numbered in detection order."""
    frames = [(s / 10, [_person(0.1), _person(0.6)]) for s in range(5)]

    first = sorted(_clip(frames).frames[-1].boxes, key=lambda b: b.box[0])

    assert [b.track for b in first] == [1, 2]
