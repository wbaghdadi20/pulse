from datetime import datetime
from typing import Any

from celery import Task, shared_task

from core.mail import MAIL_SOFT_TIME_LIMIT_S, MAIL_TIME_LIMIT_S, again_if_stuck

from . import mailing, mfa_notices, password_reset, recovery, services


@shared_task
def delete_ended_sessions() -> int:
    return services.delete_ended_sessions()


@shared_task
def delete_old_account_events() -> int:
    return services.delete_old_account_events()


@shared_task
def delete_old_recovery_proofs() -> int:
    return recovery.delete_old()


@shared_task
def delete_expired_password_resets() -> int:
    return password_reset.delete_expired()


@shared_task(
    bind=True,
    soft_time_limit=MAIL_SOFT_TIME_LIMIT_S,
    time_limit=MAIL_TIME_LIMIT_S,
    max_retries=len(password_reset.RESET_MAIL_DELAYS_S),
)
def send_password_reset(
    self: Task[Any, Any], user_id: int | None, since: datetime | None = None
) -> None:
    """The account's id, None for an email with no account: never the email, which
    the worker logs on receiving the message, nor the token, made in the attempt.
    `since` tells a copy of the message from a newer request (`send_link`); a message
    of a release before it has none."""
    with again_if_stuck(self):
        retry = password_reset.send_link(user_id, since, self.request.retries)
    if retry is not None:
        raise self.retry(args=(user_id, retry.since), countdown=retry.wait_s)


@shared_task(
    bind=True,
    soft_time_limit=MAIL_SOFT_TIME_LIMIT_S,
    time_limit=MAIL_TIME_LIMIT_S,
    max_retries=len(mailing.NOTICE_MAIL_DELAYS_S),
)
def send_password_notice(self: Task[Any, Any], user_id: int) -> None:
    with again_if_stuck(self):
        wait = password_reset.send_notice(user_id, self.request.retries)
    if wait is not None:
        raise self.retry(countdown=wait)


@shared_task(
    bind=True,
    soft_time_limit=MAIL_SOFT_TIME_LIMIT_S,
    time_limit=MAIL_TIME_LIMIT_S,
    max_retries=len(mailing.NOTICE_MAIL_DELAYS_S),
)
def send_mfa_notice(self: Task[Any, Any], event_id: int) -> None:
    """The account event's id: the task reads whose account and what happened."""
    with again_if_stuck(self):
        wait = mfa_notices.send(event_id, self.request.retries)
    if wait is not None:
        raise self.retry(countdown=wait)
