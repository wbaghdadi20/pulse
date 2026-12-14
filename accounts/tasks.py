from typing import Any

from celery import Task, shared_task

from . import password_reset, recovery, services

# A whole attempt, the relay's slowness included: smtplib's timeout bounds each read
# only (docs/adr/0045, D8).
MAIL_SOFT_TIME_LIMIT_S = 50
MAIL_TIME_LIMIT_S = 60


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
    bind=True, soft_time_limit=MAIL_SOFT_TIME_LIMIT_S, time_limit=MAIL_TIME_LIMIT_S
)
def send_password_reset(self: Task[Any, Any], user_id: int | None) -> None:
    """The account's id, None for an email with no account: never the email, which
    the worker logs on receiving the message, nor the token, made in the attempt."""
    wait = password_reset.send_link(user_id, self.request.retries)
    if wait is not None:
        raise self.retry(countdown=wait, max_retries=None)


@shared_task(
    bind=True, soft_time_limit=MAIL_SOFT_TIME_LIMIT_S, time_limit=MAIL_TIME_LIMIT_S
)
def send_password_notice(self: Task[Any, Any], user_id: int) -> None:
    wait = password_reset.send_notice(user_id, self.request.retries)
    if wait is not None:
        raise self.retry(countdown=wait, max_retries=None)
