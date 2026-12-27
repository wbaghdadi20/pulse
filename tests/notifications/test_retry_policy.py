"""The retry policy (deliveries.next_attempt_at, and next_probe_at for a destination that
is down), as properties: never sooner than half its delay, never later than the delay or
the window's end, unless a receiver asked to wait longer."""

from datetime import UTC, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from notifications.deliveries import (
    FIRST_DELAY,
    MAX_DELAY,
    MAX_RETRY_AFTER,
    next_attempt_at,
    next_probe_at,
)

NOW = datetime(2026, 12, 14, 10, 0, tzinfo=UTC)

attempts = st.integers(min_value=1, max_value=2000)
window_left = st.timedeltas(min_value=timedelta(0), max_value=timedelta(hours=6))
jitters = st.floats(min_value=0.5, max_value=1)


def ceiling(n: int) -> timedelta:
    return FIRST_DELAY * 2 ** (n - 1) if n < 6 else MAX_DELAY


@given(attempts, window_left, jitters)
def test_a_retry_falls_between_half_its_delay_and_its_delay_or_the_windows_end(
    n, left, jitter
):
    due = next_attempt_at(n, NOW, NOW + left, None, jitter)

    assert due <= NOW + left
    assert due <= NOW + ceiling(n)
    assert due >= min(NOW + ceiling(n) / 2, NOW + left)


@given(attempts, window_left, jitters, st.integers(min_value=1, max_value=10 * 3600))
def test_a_longer_retry_after_is_waited_for_up_to_an_hour(n, left, jitter, seconds):
    asked = timedelta(seconds=seconds)

    due = next_attempt_at(n, NOW, NOW + left, asked, jitter)

    assert due <= NOW + max(min(asked, MAX_RETRY_AFTER), ceiling(n))
    if asked > ceiling(n):
        assert due == NOW + min(asked, MAX_RETRY_AFTER)


@given(jitters)
def test_the_delays_double_from_fifteen_seconds_to_five_minutes(jitter):
    far = NOW + timedelta(days=1)
    waits = [
        (next_attempt_at(n, NOW, far, None, jitter) - NOW).total_seconds()
        for n in range(1, 9)
    ]

    for wait, top in zip(waits, [15, 30, 60, 120, 240, 300, 300, 300], strict=True):
        assert top / 2 <= wait <= top


failing = st.timedeltas(min_value=timedelta(0), max_value=timedelta(hours=6))


@given(failing, jitters)
def test_a_probe_falls_between_half_and_all_of_its_delay(for_so_long, jitter):
    top = min(FIRST_DELAY + for_so_long, MAX_DELAY)

    assert NOW + top / 2 <= next_probe_at(NOW, for_so_long, jitter) <= NOW + top


@given(st.lists(jitters, min_size=1, max_size=30))
def test_a_probe_is_never_later_than_the_own_next_try_of_one_delivery_failing_as_long(
    draws,
):
    now, end = NOW, NOW + timedelta(days=1)
    for n, jitter in enumerate(draws, start=1):
        own = next_attempt_at(n, now, end, None, jitter)
        assert next_probe_at(now, now - NOW, jitter) <= own
        now = own
