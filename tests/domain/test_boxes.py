import itertools
import random

from vigisift.domain.boxes import Detection, IouTracker, best_pairs, iou, to_json, track_clip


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


START = {"person": 0.4}


def _ids(clip_frames: list[tuple[float, list[Detection]]]) -> list[set[int]]:
    clip = track_clip(640, 480, 0.1, clip_frames, start_score=START)
    return [{b.track for b in frame.boxes} for frame in clip.frames]


def test_someone_hidden_for_two_seconds_keeps_their_id() -> None:
    """The bug that started this: a person walked behind another and came back as a new #."""
    walking = [_person(0.1 + step * 0.01) for step in range(60)]
    hidden = range(20, 40)  # two seconds behind someone
    frames = [(step / 10, [] if step in hidden else [walking[step]]) for step in range(60)]

    seen = _ids(frames)

    assert set().union(*seen) == {1}
    assert seen[45] == {1}


def test_a_person_reappears_where_they_were_heading() -> None:
    """Walking on while hidden: the box at the last place no longer overlaps where they are."""
    frames = [(step / 10, [_person(0.05 + step * 0.03)]) for step in range(10)]
    frames += [(step / 10, []) for step in range(10, 16)]
    frames += [(step / 10, [_person(0.05 + step * 0.03)]) for step in range(16, 22)]

    assert set().union(*_ids(frames)) == {1}


def test_two_people_crossing_keep_their_own_ids() -> None:
    left = [_person(0.1 + step * 0.03) for step in range(25)]
    right = [_person(0.8 - step * 0.03) for step in range(25)]
    frames = []
    for step in range(25):
        crossing = 10 <= step <= 14  # the one behind is hidden while they pass
        frames.append((step / 10, [left[step]] if crossing else [left[step], right[step]]))
    clip = track_clip(640, 480, 0.1, frames, start_score=START)

    first, last = clip.frames[0], clip.frames[-1]
    start = {round(b.box[0], 2): b.track for b in first.boxes}
    end = {round(b.box[0], 2): b.track for b in last.boxes}
    assert start == {0.1: 1, 0.8: 2}
    assert end == {round(0.1 + 24 * 0.03, 2): 1, round(0.8 - 24 * 0.03, 2): 2}


def test_a_faint_box_continues_a_person_but_never_starts_one() -> None:
    frames = [(step / 10, [_person(0.1, 0.9)]) for step in range(5)]
    frames += [(step / 10, [_person(0.1, 0.2)]) for step in range(5, 10)]  # half hidden
    frames += [(step / 10, [_person(0.6, 0.2)]) for step in range(10)]  # faint, alone: noise
    frames.sort(key=lambda frame: frame[0])
    merged: dict[float, list[Detection]] = {}
    for t, detections in frames:
        merged.setdefault(t, []).extend(detections)

    seen = _ids(sorted(merged.items()))

    assert set().union(*seen) == {1}, "the faint box on its own never became a person"
    assert all(ids == {1} for ids in seen), "the half-hidden person kept their box and id"


def test_part_of_a_followed_person_is_not_a_second_person() -> None:
    """An upper body seen over someone in front is inside the person's own box."""
    whole = Detection("person", 0.9, (0.1, 0.1, 0.2, 0.8))
    upper = Detection("person", 0.6, (0.12, 0.1, 0.16, 0.35))
    frames = [(step / 10, [whole] + ([upper] if step >= 3 else [])) for step in range(10)]

    assert set().union(*_ids(frames)) == {1}


def test_a_short_gap_is_drawn_where_the_person_most_likely_was() -> None:
    frames = [(0.0, [_person(0.1)]), (0.1, [_person(0.12)]), (0.2, [_person(0.14)])]
    frames += [(0.3, []), (0.4, [])]
    frames += [(0.5, [_person(0.2)]), (0.6, [_person(0.22)])]

    clip = track_clip(640, 480, 0.1, frames, start_score=START)

    [guess] = clip.frames[3].boxes
    assert guess.track == 1
    assert guess.box[0] == 0.14 + (0.2 - 0.14) / 3


def test_a_long_gap_stays_empty() -> None:
    frames = [(step / 10, [_person(0.1)]) for step in range(5)]
    frames += [(step / 10, []) for step in range(5, 25)]
    frames += [(step / 10, [_person(0.1)]) for step in range(25, 30)]

    seen = _ids(frames)

    assert seen[10] == set(), "two seconds unseen: nothing is drawn rather than a guess"
    assert seen[27] == {1}


def test_the_pairing_is_the_best_overall() -> None:
    rng = random.Random(7)
    for _ in range(200):
        rows, columns = rng.randint(1, 5), rng.randint(1, 5)
        score = [[rng.choice([0.0, rng.random()]) for _ in range(columns)] for _ in range(rows)]
        pairs = best_pairs(score)
        assert len({r for r, _ in pairs}) == len(pairs) == len({c for _, c in pairs})
        best = 0.0
        for chosen in itertools.permutations(range(max(rows, columns)), rows):
            total = sum(score[r][c] for r, c in enumerate(chosen) if c < columns)
            best = max(best, total)
        assert abs(sum(score[r][c] for r, c in pairs) - best) < 1e-9
