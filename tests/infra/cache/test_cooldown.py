import asyncio

from redis.asyncio import Redis

from vigisift.infra.cache.cooldown import RedisCooldown


async def test_twenty_instances_asking_at_once_get_one_claim(redis: Redis) -> None:
    cooldown = RedisCooldown(redis)

    wins = await asyncio.gather(*(cooldown.acquire("reconcile:demo", 60) for _ in range(20)))

    assert sum(wins) == 1, "SET NX is atomic: exactly one instance runs the job"


async def test_claims_are_per_key(redis: Redis) -> None:
    cooldown = RedisCooldown(redis)

    assert await cooldown.acquire("reconcile:demo", 60)
    assert await cooldown.acquire("reconcile:warehouse", 60)
