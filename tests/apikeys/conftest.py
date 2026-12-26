from functools import partial

import pytest

from core import ratelimit

NOW = 1_800_000_030


@pytest.fixture
def one_key_minute(monkeypatch: pytest.MonkeyPatch, one_clock_minute) -> float:
    """The failed-key counter, and every other, in one rate-limit window."""
    monkeypatch.setattr(ratelimit, "peek", partial(ratelimit.peek, now=NOW))
    monkeypatch.setattr(
        ratelimit, "or_in_process", partial(ratelimit.or_in_process, now=NOW)
    )
    return NOW


def failures_counted(address: str = "127.0.0.1") -> object:
    return ratelimit.counters.get(f"rl:badkey:{address}:{NOW // ratelimit.WINDOW_S}")
