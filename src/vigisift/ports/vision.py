from typing import Protocol

from vigisift.domain.boxes import ClipBoxes


class ClipUnreadableError(Exception):
    """The clip isn't a video the decoder can read."""


class ClipBoxer(Protocol):
    """Find and follow objects through a clip, for the console to draw boxes over it."""

    async def boxes(self, clip: bytes) -> ClipBoxes: ...

    def close(self) -> None: ...
