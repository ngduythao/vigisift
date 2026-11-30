from vigisift.domain.boxes import ClipBoxes, FrameBoxes, TrackedBox, to_json


def test_json_is_compact_rows() -> None:
    box = TrackedBox(1, "person", 0.876, (0.123456, 0.1, 0.2, 0.6))
    clip = ClipBoxes(640, 480, 0.1, (FrameBoxes(0.0, (box,)),))

    data = to_json(clip)

    assert data["width"] == 640 and data["step"] == 0.1
    assert data["frames"] == [{"t": 0.0, "boxes": [[1, "person", 0.88, 0.1235, 0.1, 0.2, 0.6]]}]
