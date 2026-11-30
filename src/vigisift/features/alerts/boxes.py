"""Boxes over an alert's clip: worked out once per clip, then read from the cache."""

import asyncio
import json
import logging
import weakref
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from fastapi import HTTPException

from vigisift.domain.boxes import to_json
from vigisift.ports.frigate import FrigateClipMissingError, FrigateSite, FrigateUnavailableError
from vigisift.ports.vision import ClipBoxer, ClipUnreadableError
from vigisift.runtime import Runtime

log = logging.getLogger(__name__)

# Bump when the model, thresholds, tracker or JSON shape change, so cached boxes from before
# are not served for the 7 days they would otherwise live. v2: IDs kept through occlusion.
CACHE_VERSION = "v2"
# Clips waiting for the detector, beyond which a new one is turned away (the page then plays
# it without boxes) rather than queueing behind work nobody may still be looking at.
MAX_WAITING = 4


@dataclass
class _Jobs:
    running: dict[str, asyncio.Task[str]] = field(default_factory=dict)
    # One clip downloaded and worked out at a time: a queued clip isn't held in memory.
    turn: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(1))


# Per event loop: tests (and anything else) running several loops don't share tasks.
_jobs: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _Jobs] = weakref.WeakKeyDictionary()


def _here() -> _Jobs:
    return _jobs.setdefault(asyncio.get_running_loop(), _Jobs())


def _finished(jobs: _Jobs, key: str) -> Callable[[asyncio.Task[str]], None]:
    def done(task: asyncio.Task[str]) -> None:
        jobs.running.pop(key, None)
        # Read the failure: when everyone waiting has left, asyncio would otherwise log it
        # as an error nobody handled.
        if not task.cancelled():
            task.exception()

    return done


async def _once(key: str, work: Callable[[], Awaitable[str]]) -> str:
    jobs = _here()
    task = jobs.running.get(key)
    if task is None:
        if len(jobs.running) >= MAX_WAITING:
            raise HTTPException(status_code=503, detail="boxes_busy")

        async def in_turn() -> str:
            async with jobs.turn:
                return await work()

        task = asyncio.ensure_future(in_turn())
        jobs.running[key] = task
        task.add_done_callback(_finished(jobs, key))
    # Shielded: an operator moving on to the next alert cancels their request, not the work
    # the others (and the cache) are waiting for.
    return await asyncio.shield(task)


async def _download(runtime: Runtime, site: FrigateSite, review_id: str) -> bytes:
    limit = runtime.settings.box_max_clip_mb * 1024 * 1024
    clip = bytearray()
    try:
        async for chunk in runtime.frigate.review_clip(site, review_id):
            clip += chunk
            if len(clip) > limit:
                raise HTTPException(status_code=404, detail="clip_too_large")
    except FrigateClipMissingError as error:
        raise HTTPException(status_code=404, detail="clip_not_available") from error
    except FrigateUnavailableError as error:
        log.warning("boxes: clip unavailable: %s", error)
        raise HTTPException(status_code=503, detail="frigate_unavailable") from error
    return bytes(clip)


async def clip_boxes(
    runtime: Runtime, boxer: ClipBoxer, site: FrigateSite, review_id: str, *, final: bool
) -> str:
    """The boxes as JSON text, from the cache or worked out now.

    Only a `final` clip (its alert ended a while ago) is cached: while an alert is still
    open, Frigate serves the clip so far, and boxes for that would stop part way through
    the full clip.
    """
    key = f"{CACHE_VERSION}:{site.id}/{review_id}"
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
        if final:
            await runtime.box_cache.put(key, text)
        return text

    return await _once(key, work)
