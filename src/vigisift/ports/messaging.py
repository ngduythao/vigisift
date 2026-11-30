from collections.abc import Callable, Coroutine
from typing import Any, Protocol

Handler = Callable[[str, str], Coroutine[Any, Any, None]]


class MqttClient(Protocol):
    """The way out to MQTT.

    A handler is a coroutine taking (topic, payload); the adapter runs it on the
    event loop, even when the client library calls back from its own thread.
    """

    def publish(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> None: ...

    def subscribe(
        self, topic: str, handler: Handler, shared_group: str | None = None, workers: int = 2
    ) -> None:
        """`workers` handlers run at once for this topic; 1 keeps the messages in order."""
        ...

    def is_connected(self) -> bool:
        """Connected to the broker now. While it's False, a command would only wait in a queue."""
        ...

    def close(self) -> None: ...
