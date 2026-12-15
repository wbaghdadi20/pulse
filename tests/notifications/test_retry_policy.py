"""The retry policy (deliveries.next_attempt_at), as properties: never sooner than half
its delay, never later than the delay or the window's end, unless a receiver asked
to wait longer."""

import random
from datetime import UTC, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from notifications.deliveries import (
    FIRST_DELAY,
    MAX_DELAY,
    MAX_RETRY_AFTER,
    next_attempt_at,
)

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)

attempts = st.integers(min_value=1, max_value=40)
window_left = st.timedeltas(min_value=timedelta(0), max_value=timedelta(hours=6))
seeds = st.integers(min_value=0, max_value=2**32)


def ceiling(n: int) -> timedelta:
    top: timedelta = min(FIRST_DELAY * 2 ** (n - 1), MAX_DELAY)
    return top


@given(attempts, window_left, seeds)
def test_a_retry_falls_between_half_its_delay_and_its_delay_or_the_windows_end(
    n, left, seed
):
    due = next_attempt_at(n, NOW, NOW + left, None, random.Random(seed))

    assert due <= NOW + left
    assert due <= NOW + ceiling(n)
    assert due >= min(NOW + ceiling(n) / 2, NOW + left)


@given(attempts, window_left, seeds, st.integers(min_value=1, max_value=10 * 3600))
def test_a_longer_retry_after_is_waited_for_up_to_an_hour(n, left, seed, seconds):
    asked = timedelta(seconds=seconds)

    due = next_attempt_at(n, NOW, NOW + left, asked, random.Random(seed))

    assert due <= NOW + max(min(asked, MAX_RETRY_AFTER), ceiling(n))
    if asked > ceiling(n):
        assert due == NOW + min(asked, MAX_RETRY_AFTER)


@given(seeds)
def test_the_delays_double_from_fifteen_seconds_to_five_minutes(seed):
    far = NOW + timedelta(days=1)
    waits = [
        (next_attempt_at(n, NOW, far, None, random.Random(seed)) - NOW).total_seconds()
        for n in range(1, 9)
    ]

    for wait, top in zip(waits, [15, 30, 60, 120, 240, 300, 300, 300], strict=True):
        assert top / 2 <= wait <= top
