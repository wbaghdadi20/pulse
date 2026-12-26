from functools import partial

import pytest

from core import ratelimit

NOW = 1_800_000_030


@pytest.fixture
def one_key_minute(monkeypatch: pytest.MonkeyPatch, one_clock_minute) -> float:
    """The failed-key counter, and every other, in one rate-limit window."""
    for count in ("peek_or_in_process", "or_in_process"):
        monkeypatch.setattr(
            ratelimit, count, partial(getattr(ratelimit, count), now=NOW)
        )
    return NOW


def failures_counted(address: str = "127.0.0.1") -> object:
    return ratelimit.counters.get(f"rl:badkey:{address}:{NOW // ratelimit.WINDOW_S}")
