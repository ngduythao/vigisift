"""Boxes over an alert's clip: worked out once per clip, then read from the cache."""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable

from fastapi import HTTPException

from vigisift.domain.boxes import to_json
from vigisift.ports.frigate import FrigateClipMissingError, FrigateSite, FrigateUnavailableError
from vigisift.ports.vision import ClipBoxer, ClipUnreadableError
from vigisift.runtime import Runtime

log = logging.getLogger(__name__)

# Clips being worked out in this process: a second operator opening the same alert waits
# for the first result instead of starting the detector again.
_running: dict[str, asyncio.Task[str]] = {}


async def _once(key: str, work: Callable[[], Awaitable[str]]) -> str:
    task = _running.get(key)
    if task is None:
        task = asyncio.ensure_future(work())
        _running[key] = task
        task.add_done_callback(lambda _: _running.pop(key, None))
    # Shielded: an operator moving on to the next alert cancels their request, not the work
    # the others (and the cache) are waiting for.
    return await asyncio.shield(task)


async def _download(runtime: Runtime, site: FrigateSite, review_id: str) -> bytes:
    try:
        return b"".join([chunk async for chunk in runtime.frigate.review_clip(site, review_id)])
    except FrigateClipMissingError as error:
        raise HTTPException(status_code=404, detail="clip_not_available") from error
    except FrigateUnavailableError as error:
        log.warning("boxes: clip unavailable: %s", error)
        raise HTTPException(status_code=503, detail="frigate_unavailable") from error


async def clip_boxes(runtime: Runtime, boxer: ClipBoxer, site: FrigateSite, review_id: str) -> str:
    """The boxes as JSON text, from the cache or worked out now."""
    key = f"{site.id}/{review_id}"
    if (cached := await runtime.box_cache.get(key)) is not None:
        return cached

    async def work() -> str:
        clip = await _download(runtime, site, review_id)
        try:
            found = await boxer.boxes(clip)
        except ClipUnreadableError as error:
            log.warning("boxes: %s unreadable: %s", key, error)
            raise HTTPException(status_code=404, detail="clip_unreadable") from error
        text = json.dumps(to_json(found), separators=(",", ":"))
        await runtime.box_cache.put(key, text)
        return text

    return await _once(key, work)
