import ipaddress
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from vigisift.domain.operator import Operator
from vigisift.features.auth import repository
from vigisift.features.auth.passwords import verify_password
from vigisift.ports.cache import LoginAttempts


class TooManyAttemptsError(Exception):
    pass


class InvalidCredentialsError(Exception):
    pass


@dataclass(frozen=True)
class LoginPolicy:
    # Attempts for one (IP, username) pair: stops password guessing from one machine.
    max_failures: int
    window_sec: int
    # A shared ceiling per name (distributed guessing) and per IP (one machine
    # trying many names). Much higher than the per-pair ceiling; and since one client is
    # stopped at its pair ceiling first, it can't lock out an on-duty operator's account.
    user_ceiling_factor: int = 10
    ip_ceiling_factor: int = 20


async def authenticate(
    session: AsyncSession,
    attempts: LoginAttempts,
    policy: LoginPolicy,
    username: str,
    password: str,
    client_ip: str,
) -> tuple[Operator, int]:
    """Check the password, with guessing protection. Returns the operator and session epoch.

    Each attempt is COUNTED BEFORE checking the password, by an atomic increment:
    with 100 concurrent requests only `max_failures` get checked, and the rest
    are refused. While blocked even the right password is refused, or a guesser would
    still know when they hit it. The returned error doesn't say which names are real.

    The counters are taken one at a time, narrowest first, and an attempt refused by one never
    reaches the next. So one client hammering a name stops at the pair ceiling and adds only
    `max_failures` to the name's shared count: it can't lock the operator out everywhere. Only
    guessing spread over many addresses reaches the name's ceiling, and that's what it is for.
    """
    user = username.lower()
    client = client_key(client_ip)
    limits = (
        (f"pair:{client}|{user}", policy.max_failures),
        (f"ip:{client}", policy.max_failures * policy.ip_ceiling_factor),
        (f"user:{user}", policy.max_failures * policy.user_ceiling_factor),
    )
    for key, limit in limits:
        if await attempts.hit(key, policy.window_sec) > limit:
            raise TooManyAttemptsError
    (pair, _), (ip_key, _), (user_key, _) = limits
    found = await repository.credentials(session, user)
    if not await verify_password(found[1] if found else None, password) or found is None:
        raise InvalidCredentialsError
    await attempts.reset(pair)
    await attempts.release(user_key)
    await attempts.release(ip_key)
    operator, _, epoch = found
    return operator, epoch


def client_key(client_ip: str) -> str:
    """The address an attempt is counted under. IPv6 by /64: one host is usually given a whole
    /64, so counting single addresses would hand it billions of fresh counters."""
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return client_ip
    if address.version == 6:
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)
