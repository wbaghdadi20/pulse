"""How many checks an organization may run at once (docs/adr/0069).

A safety rule of the installation, so not one of orgs.limits's values, which may differ
per organization: while others are active, PULSE_CHECKS_PER_ORGANIZATION, and never more
than half of the worker's processes. An organization that is alone gets every process.

Alone: nobody else has a check running, or due before a check started now has ended.
Only the tick sees every organization; it notes in Redis who is alone, for the claims
between two ticks. The note ends by itself: with no tick or no Redis, the cap holds.
"""

import json
from dataclasses import asdict, dataclass
from datetime import timedelta

import redis
from django.conf import settings

from orgs.tenancy import current_schema

from . import clients

ALONE = "pipeline:checks:alone"
HELD_BACK = "pipeline:checks:held_back"
# Three ticks: one that fails or is late changes nothing.
NOTED_FOR_S = 15
# A check started on the note's last second, and killed at run_check's time limit.
LENT_BACK_IN = timedelta(seconds=90)


@dataclass(frozen=True)
class HeldBack:
    """What waited too long behind its own organization's checks at the last tick."""

    organizations: int
    checks: int
    """Only those that waited too long."""
    longest_wait_s: int


def cap() -> int:
    half = settings.PULSE_WORKER_CONCURRENCY // 2
    return max(min(settings.PULSE_CHECKS_PER_ORGANIZATION, half), 1)


def allowed() -> int:
    """The current organization's share now."""
    try:
        alone = clients.bounded_redis_client().get(ALONE)
    except redis.RedisError:
        return cap()
    if alone == current_schema().encode():
        return max(settings.PULSE_WORKER_CONCURRENCY, 1)
    return cap()


def lending() -> bool:
    """Whether the current organization may start a check beyond the cap now."""
    return allowed() > cap()


def note(alone: str | None, held_back: list[HeldBack], *, took_s: float) -> None:
    """What a tick found, that took `took_s` to look: its first look is that old."""
    left_ms = int((NOTED_FOR_S - took_s) * 1000)
    in_all = HeldBack(
        organizations=sum(h.organizations for h in held_back),
        checks=sum(h.checks for h in held_back),
        longest_wait_s=max((h.longest_wait_s for h in held_back), default=0),
    )
    pipe = clients.bounded_redis_client().pipeline()
    pipe.delete(ALONE)
    if alone is not None and left_ms > 0:
        pipe.set(ALONE, alone, px=left_ms)
    pipe.set(HELD_BACK, json.dumps(asdict(in_all)), ex=NOTED_FOR_S)
    pipe.execute()


def held_back() -> HeldBack | None:
    """None: no tick has said so lately."""
    found = clients.bounded_redis_client().get(HELD_BACK)
    return None if found is None else HeldBack(**json.loads(found))
