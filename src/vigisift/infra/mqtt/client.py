import asyncio
import contextlib
import logging
import os
import socket
import time
from typing import Any

import paho.mqtt.client as paho
from paho.mqtt.enums import CallbackAPIVersion

from vigisift.ports.messaging import Handler

log = logging.getLogger(__name__)

# Every payload VigiSift handles is a few KB at most (a Frigate review is 1-3 KB). Anything far
# bigger is a device bug or an attack, and is dropped before it's decoded.
MAX_PAYLOAD_BYTES = 64 * 1024
# Messages waiting per subscription. Past this the newest are dropped: reconcile backfills
# alerts, the sweep settles commands, and the next telemetry replaces a lost one.
QUEUE_SIZE = 1000
_DROP_LOG_EVERY_SEC = 10.0


class Subscription:
    """One topic's handler, fed through its own bounded queue on the loop that subscribed.

    paho calls back from its own network thread, which must never wait: it also sends PUBACKs,
    pings and outgoing commands. So a message only goes into the queue there, and `workers`
    tasks on the event loop run the handler. Each topic has its own queue, so a device flooding
    telemetry can't hold up acks or Frigate's reviews, and the workers of all topics together
    stay under the database pool's size.
    """

    def __init__(
        self,
        topic: str,
        handler: Handler,
        shared_group: str | None,
        loop: asyncio.AbstractEventLoop,
        workers: int = 2,
    ) -> None:
        self.topic = topic
        self.handler = handler
        self.shared_group = shared_group
        self.loop = loop
        self._queue: asyncio.Queue[tuple[str, str]] = asyncio.Queue(QUEUE_SIZE)
        self._workers = [loop.create_task(self._work()) for _ in range(workers)]
        self._dropped = 0
        self._dropped_logged_at = 0.0

    @property
    def wire_topic(self) -> str:
        # Shared subscription: the broker gives each message to exactly ONE member
        # of the group. With 2 API instances, each telemetry message is stored
        # once rather than once per instance.
        if self.shared_group:
            return f"$share/{self.shared_group}/{self.topic}"
        return self.topic

    def offer(self, topic: str, payload: str) -> None:
        """Queue a message for the handler. Safe to call from any thread; never waits."""
        with contextlib.suppress(RuntimeError):  # the loop has closed: shutting down
            self.loop.call_soon_threadsafe(self._put, topic, payload)

    def close(self) -> None:
        for worker in self._workers:
            worker.cancel()

    def _put(self, topic: str, payload: str) -> None:
        try:
            self._queue.put_nowait((topic, payload))
        except asyncio.QueueFull:
            self._dropped += 1
            now = time.monotonic()
            if now - self._dropped_logged_at >= _DROP_LOG_EVERY_SEC:
                log.warning(
                    "%s: handlers can't keep up, %d messages dropped so far",
                    self.topic,
                    self._dropped,
                )
                self._dropped_logged_at = now

    async def _work(self) -> None:
        while True:
            topic, payload = await self._queue.get()
            try:
                await self.handler(topic, payload)
            except Exception:
                # A handler that raises (the DB going down, say) would otherwise lose the
                # message without one line in the log.
                log.exception("handler for %s failed", topic)
            finally:
                self._queue.task_done()

    async def drain(self) -> None:
        """Wait until every queued message has been handled (for tests)."""
        await self._queue.join()


def dispatch(subscriptions: list[Subscription], topic: str, payload: str) -> None:
    """Queue the message for each subscription whose topic matches."""
    for subscription in subscriptions:
        # The broker returns the real topic (device/lamp-1/telemetry), without the
        # $share prefix, so match against the original topic.
        if paho.topic_matches_sub(subscription.topic, topic):
            subscription.offer(topic, payload)


def decode(topic: str, payload: bytes | bytearray) -> str | None:
    """The payload as text, or None (logged, without its content) if it can't be handled."""
    if len(payload) > MAX_PAYLOAD_BYTES:
        log.warning("dropped a %d-byte message on %s: too big", len(payload), topic)
        return None
    try:
        return payload.decode()
    except UnicodeDecodeError:
        log.warning("dropped a message on %s: not UTF-8", topic)
        return None


class PahoMqttClient:
    def __init__(
        self,
        host: str,
        port: int,
        username: str | None = None,
        password: str | None = None,
        client_id: str | None = None,
        *,
        tls: bool = False,
        ca_file: str | None = None,
    ) -> None:
        # client_id must be unique: the broker kicks the old connection when a new one uses
        # the same id, and two instances sharing an id keep kicking each other.
        self._client = paho.Client(
            CallbackAPIVersion.VERSION2,
            client_id=client_id or f"vigisift-{socket.gethostname()}-{os.getpid()}",
        )
        # paho re-raises an exception from a callback, and that ends its network thread for
        # good: the process looks alive but hears nothing. `_on_message` catches everything
        # itself; this is the second guard.
        self._client.suppress_exceptions = True
        # ...and with no logger paho swallows those exceptions silently.
        self._client.enable_logger(log)
        if username:
            self._client.username_pw_set(username, password)
        if tls:
            # Verifies the broker's certificate and name; `ca_file` None means the system's CAs.
            self._client.tls_set(ca_certs=ca_file)
        self._subscriptions: list[Subscription] = []
        self._closing = False
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        self._client.connect(host, port, keepalive=30)
        self._client.loop_start()

    def _on_connect(
        self, client: paho.Client, _u: object, _f: object, reason: Any, _p: object
    ) -> None:
        # After a lost connection paho reconnects, but the clean session means the broker
        # forgot the subscriptions. Without resubscribing here the server is "alive" but deaf.
        if reason.is_failure:
            log.warning("MQTT broker refused the connection: %s", reason)
            return
        log.info("connected to the MQTT broker")
        for subscription in self._subscriptions:
            client.subscribe(subscription.wire_topic, qos=1)

    def _on_disconnect(self, _c: object, _u: object, _f: object, reason: Any, _p: object) -> None:
        if not self._closing:
            log.warning("lost the MQTT broker (%s); reconnecting", reason)

    def _on_message(self, _c: object, _u: object, message: paho.MQTTMessage) -> None:
        try:
            payload = decode(message.topic, message.payload)
            if payload is not None:
                dispatch(self._subscriptions, message.topic, payload)
        except Exception:
            log.exception("couldn't take a message on %s", message.topic)

    def is_connected(self) -> bool:
        # A dead network thread leaves paho's state at "connected", so check the thread too.
        thread = self._client._thread
        return self._client.is_connected() and thread is not None and thread.is_alive()

    def publish(self, topic: str, payload: str, qos: int = 0, retain: bool = False) -> None:
        info = self._client.publish(topic, payload, qos=qos, retain=retain)
        if info.rc != paho.MQTT_ERR_SUCCESS:
            # paho keeps a QoS 1 message published while disconnected and sends it on reconnect.
            log.warning(
                "MQTT publish on %s queued, not sent yet: %s", topic, paho.error_string(info.rc)
            )

    def subscribe(
        self, topic: str, handler: Handler, shared_group: str | None = None, workers: int = 2
    ) -> None:
        subscription = Subscription(
            topic, handler, shared_group, asyncio.get_running_loop(), workers
        )
        self._subscriptions.append(subscription)
        self._client.subscribe(subscription.wire_topic, qos=1)

    def close(self) -> None:
        self._closing = True
        self._client.disconnect()
        self._client.loop_stop()
        for subscription in self._subscriptions:
            subscription.close()
