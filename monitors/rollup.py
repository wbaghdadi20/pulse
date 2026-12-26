"""The hourly job of each organization: hours, then the days they complete, summed
up; then what is kept long enough deleted (docs/adr/0024, docs/adr/0055,
docs/adr/0065)."""

from django.db import OperationalError, connection, transaction

from core.db import lock_not_granted, time_out_lock_waits

from . import daily, estimates, retention


def hourly() -> tuple[int, int, int, int, int] | None:
    """In one transaction: hours summed up, days summed up, then checks, hours and
    days deleted, each count in that order. None: a lock was not granted within
    retention.ROLL_UP_LOCK_TIMEOUT_MS, and nothing changed."""
    try:
        with transaction.atomic():
            time_out_lock_waits(
                connection, retention.ROLL_UP_LOCK_TIMEOUT_MS, transaction_only=True
            )
            hours = retention.roll_up()
            estimates.fill()
            return (
                hours,
                daily.roll_up_days(),
                retention.prune(),
                retention.forget(),
                daily.forget_days(),
            )
    except OperationalError as exc:
        if lock_not_granted(exc):
            return None
        raise
