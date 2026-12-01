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
    # A client that signed in to a name is "known" to it this long, and skips the name's
    # shared ceiling (OWASP's "device cookie" idea, keyed by address): guessing spread over many
    # addresses can then lock a name only for clients it has never seen sign in.
    known_client_sec: int = 30 * 24 * 3600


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
    `max_failures` to the name's shared count. Guessing spread over many addresses reaches the
    name's ceiling, but clients that signed in to the name before are let past it.
    """
    user = username.lower()
    client = client_key(client_ip)
    pair, ip_key, user_key = f"pair:{client}|{user}", f"ip:{client}", f"user:{user}"
    known = await attempts.knows(pair)
    limits = [
        (pair, policy.max_failures),
        (ip_key, policy.max_failures * policy.ip_ceiling_factor),
    ]
    if not known:
        limits.append((user_key, policy.max_failures * policy.user_ceiling_factor))
    for key, limit in limits:
        if await attempts.hit(key, policy.window_sec) > limit:
            raise TooManyAttemptsError
    found = await repository.credentials(session, user)
    if not await verify_password(found[1] if found else None, password) or found is None:
        raise InvalidCredentialsError
    await attempts.reset(pair)
    if not known:
        await attempts.release(user_key)
    await attempts.release(ip_key)
    await attempts.remember(pair, policy.known_client_sec)
    operator, _, epoch = found
    return operator, epoch


def client_key(client_ip: str) -> str:
    """The address an attempt is counted under. IPv6 by /64: one host is usually given a whole
    /64, so counting single addresses would hand it billions of fresh counters."""
    try:
        address = ipaddress.ip_address(client_ip)
    except ValueError:
        return client_ip
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            # An IPv4 client seen through a dual-stack socket (::ffff:a.b.c.d): count the IPv4.
            return str(address.ipv4_mapped)
        return str(ipaddress.ip_network(f"{address}/64", strict=False))
    return str(address)
