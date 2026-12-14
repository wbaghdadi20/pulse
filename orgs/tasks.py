from typing import Any

from celery import Task, shared_task

from core.mail import MAIL_SOFT_TIME_LIMIT_S, MAIL_TIME_LIMIT_S

from . import invite_mail


@shared_task(
    bind=True, soft_time_limit=MAIL_SOFT_TIME_LIMIT_S, time_limit=MAIL_TIME_LIMIT_S
)
def send_invite_mail(self: Task[Any, Any], invite_id: int, round: int) -> None:
    """The invite's id and its mail round: the token is made in the attempt, never
    queued. Queued from inside the invite's organization."""
    wait = invite_mail.attempt(invite_id, round, self.request.retries)
    if wait is not None:
        raise self.retry(countdown=wait, max_retries=None)
