"""One attempt at a mail to an account, from a task, outside any transaction."""

from collections.abc import Sequence

from celery.exceptions import SoftTimeLimitExceeded

from core.mail import (
    MAIL_TIMEOUT_S,
    MailOff,
    MailRateLimited,
    MailRefused,
    MailUnavailable,
    retry_delay,
    send,
)
from core.models import MailKind

NOTICE_MAIL_DELAYS_S = (30, 60, 120, 240, 480, 900)


def attempt(
    to: str,
    subject: str,
    body: str,
    kind: MailKind,
    attempt: int,
    delays: Sequence[float],
) -> float | None:
    """0 when the relay took it; seconds until a retry; None when no retry is left
    (or the relay refused the address for good, or mail is off)."""
    try:
        send(to, subject, body, kind=kind, organization=None, timeout=MAIL_TIMEOUT_S)
    except MailOff:
        return None
    except MailRefused as exc:
        return None if exc.permanent else retry_delay(attempt, delays)
    except MailRateLimited as exc:
        return retry_delay(attempt, delays, exc.retry_after)
    except MailUnavailable, SoftTimeLimitExceeded:
        return retry_delay(attempt, delays)
    return 0
