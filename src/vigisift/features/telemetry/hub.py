import asyncio
from collections.abc import Iterator
from contextlib import contextmanager


class EventHub:
    """Where this instance's WebSocket connections receive every realtime event.

    One bounded queue per connection. When a client reads slowly, messages
    **of that client alone** are dropped, without slowing the whole system; with one
    shared queue a hung browser would stall everyone.
    """

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()

    @contextmanager
    def subscribe(self) -> Iterator[asyncio.Queue[str]]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self._subscribers.add(queue)
        try:
            yield queue
        finally:
            self._subscribers.discard(queue)

    def publish(self, message: str) -> None:
        for queue in self._subscribers:
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                continue
