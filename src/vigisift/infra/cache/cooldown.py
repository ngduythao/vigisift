from redis.asyncio import Redis


class RedisCooldown:
    """Claim a job at most once every `seconds`, across instances (reconcile, rule sync,
    retention).

    `SET key 1 NX EX seconds` is one atomic command: of two instances asking at once, exactly
    one wins. It prevents duplicate work, not wrong data: if Valkey loses the key, the worst
    case is the job running twice, which every job here tolerates.
    """

    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def acquire(self, key: str, seconds: int) -> bool:
        return bool(await self._redis.set(f"cooldown:{key}", "1", nx=True, ex=seconds))
