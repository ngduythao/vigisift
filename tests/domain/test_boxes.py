from vigisift.domain.boxes import Detection, IouTracker, iou, to_json, track_clip


def _person(x: float, score: float = 0.9) -> Detection:
    return Detection("person", score, (x, 0.1, 0.2, 0.6))


def test_overlap_is_shared_area_over_combined_area() -> None:
    assert iou((0, 0, 1, 1), (0, 0, 1, 1)) == 1
    assert iou((0, 0, 1, 1), (2, 2, 1, 1)) == 0
    assert iou((0, 0, 2, 1), (1, 0, 2, 1)) == 1 / 3


def test_a_person_keeps_their_id_while_walking() -> None:
    tracker = IouTracker()
    ids = [tracker.update([_person(0.1 + step * 0.02)])[0][0] for step in range(10)]

    assert set(ids) == {1}


def test_two_people_keep_their_own_ids() -> None:
    tracker = IouTracker()
    tracker.update([_person(0.1), _person(0.6)])

    ids = dict((d.box[0], track) for track, d in tracker.update([_person(0.62), _person(0.12)]))

    assert ids == {0.12: 1, 0.62: 2}


def test_a_bag_never_takes_over_a_persons_id() -> None:
    tracker = IouTracker()
    tracker.update([_person(0.1)])

    [(track, _)] = tracker.update([Detection("backpack", 0.5, (0.1, 0.1, 0.2, 0.6))])

    assert track == 2


def test_someone_gone_too_long_comes_back_with_a_new_id() -> None:
    tracker = IouTracker(max_missed=2)
    tracker.update([_person(0.1)])
    for _ in range(3):
        tracker.update([])

    [(track, _)] = tracker.update([_person(0.1)])

    assert track == 2


def test_a_box_seen_for_a_moment_is_dropped() -> None:
    """Three analysed frames minimum: a flash of a box is more often a mistake than a person."""
    frames = [(t / 10, [_person(0.1)] + ([_person(0.7)] if t == 2 else [])) for t in range(5)]

    clip = track_clip(640, 480, 0.1, frames)

    assert {b.track for frame in clip.frames for b in frame.boxes} == {1}


def test_json_is_compact_rows() -> None:
    clip = track_clip(640, 480, 0.1, [(t / 10, [_person(0.123456, 0.876)]) for t in range(3)])

    data = to_json(clip)

    assert data["width"] == 640 and data["step"] == 0.1
    frames = data["frames"]
    assert isinstance(frames, list)
    assert frames[0] == {"t": 0.0, "boxes": [[1, "person", 0.88, 0.1235, 0.1, 0.2, 0.6]]}
