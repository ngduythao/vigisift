from redis.asyncio import Redis


class RedisBoxCache:
    """Boxes per clip, dropped after `ttl_sec`: by then Frigate has dropped the clip too."""

    def __init__(self, redis: Redis, ttl_sec: int) -> None:
        self._redis = redis
        self._ttl = ttl_sec

    async def get(self, key: str) -> str | None:
        value = await self._redis.get(f"boxes:{key}")
        return None if value is None else str(value)

    async def put(self, key: str, boxes: str) -> None:
        await self._redis.set(f"boxes:{key}", boxes, ex=self._ttl)
