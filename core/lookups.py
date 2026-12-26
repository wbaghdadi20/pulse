"""Looking a name up during a request, which keeps an API process waiting for someone
else's name servers. Why, and the numbers: docs/adr/0015-ssrf-guard.md, amended
2026-12-26. Checks and deliveries look up in the worker, with core.ssrf alone.
"""

import logging
import threading
import time
from collections.abc import Set
from concurrent.futures import Future
from functools import partial

from orgs.tenancy import current_schema

from . import places, ratelimit, ssrf
from .errors import TooManyAttemptsError

log = logging.getLogger(__name__)

# For all the lookups one host needs, together (core.ssrf: a listed private host's
# judgement looks Pulse's own services up too), whatever the resolver retries.
FREE_S = 0.5  # any process may wait this long; longer takes a place
DEADLINE_S = 2.0
PER_MINUTE_MS = 15_000  # of lookups, for one organization
CALLER_PER_MINUTE_MS = 10_000  # and for one of its people or keys
SLOW = places.Waits(limit="slow_lookups_at_once", refused="slow_lookup_refused")
NO_ANSWER = "The name servers of this host did not answer in time. Try again."


def judge(url: str, *, allowed_private_hosts: Set[str], caller: str) -> None:
    """ssrf.safe_address for a request, raising what it raises and TimeoutError past
    the deadline. The address is not returned: whoever connects judges its own.
    `caller` names one of the organization's people or keys, or a group of them."""
    ssrf.safe_address(
        url,
        allowed_private_hosts=allowed_private_hosts,
        look_up=partial(resolve, caller=caller, since=time.monotonic()),
    )


def resolve(host: str, port: int, *, caller: str, since: float) -> list[str]:
    """ssrf.resolve within the deadline of the judgement begun at `since`, a place, and the caller's and the
    organization's time; with one of these gone, TooManyAttemptsError. An organization
    told to try again later looks nothing up until then."""
    budgets = {
        f"{spent_key()}:{caller}": CALLER_PER_MINUTE_MS,
        spent_key(): PER_MINUTE_MS,
    }
    with ratelimit.fail_closed():
        if ratelimit.counters.get(paused_key()):
            raise TooManyAttemptsError(places.RETRY_AFTER_S, limit=SLOW.limit)
        left = [ratelimit.peek(key, limit) for key, limit in budgets.items()]
    for budget in left:
        if not budget.allowed:
            raise TooManyAttemptsError(
                budget.retry_after, limit="lookup_seconds_per_minute"
            )
    started = time.monotonic()
    answer: Future[list[str]] = Future()
    # getaddrinfo cannot be stopped: past the deadline its thread ends by itself, when
    # the resolver gives up. A daemon, so that a process that stops does not wait.
    threading.Thread(target=_answer, args=(answer, host, port), daemon=True).start()
    try:
        return _within_the_deadline(answer, since)
    finally:
        spent_ms = round(1000 * (time.monotonic() - started))
        with ratelimit.fail_closed():
            for key, limit in budgets.items():
                ratelimit.fixed_window(key, limit, amount=spent_ms)


def spent_key() -> str:
    return f"lookups:{current_schema()}"


def paused_key() -> str:
    return f"lookups-paused:{current_schema()}"


def _within_the_deadline(answer: Future[list[str]], since: float) -> list[str]:
    def left(limit: float) -> float:
        return max(0.0, since + limit - time.monotonic())

    try:
        return answer.result(left(FREE_S))
    except TimeoutError:
        pass
    try:
        with places.process_place(SLOW):
            return answer.result(left(DEADLINE_S))
    except TimeoutError:
        log.warning("lookup_timed_out: no answer in %s s", DEADLINE_S)
        raise
    except TooManyAttemptsError:
        with ratelimit.fail_closed():
            ratelimit.counters.set(paused_key(), True, timeout=places.RETRY_AFTER_S)
        raise


def _answer(answer: Future[list[str]], host: str, port: int) -> None:
    try:
        answer.set_result(ssrf.resolve(host, port))
    except BaseException as exc:
        answer.set_exception(exc)
