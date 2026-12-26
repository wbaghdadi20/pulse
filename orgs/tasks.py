from typing import Any

from celery import Task, shared_task
from django.db import connection

from core.db import statements_timed_out
from core.mail import MAIL_SOFT_TIME_LIMIT_S, MAIL_TIME_LIMIT_S, again_if_stuck

from . import invite_mail, purge
from .invite_mail import INVITE_MAIL_DELAYS_S

# One transaction per object; a kill rolls back the one in progress and the next
# run takes it again. Hard only: a soft limit's exception would be caught per
# object.
PURGE_TIME_LIMIT_S = 3600


@shared_task(
    bind=True,
    soft_time_limit=MAIL_SOFT_TIME_LIMIT_S,
    time_limit=MAIL_TIME_LIMIT_S,
    max_retries=len(INVITE_MAIL_DELAYS_S),
)
def send_invite_mail(self: Task[Any, Any], invite_id: int, mail_round: int) -> None:
    """The invite's id and its mail round: the token is made in the attempt, never
    queued. Queued from inside the invite's organization."""
    with again_if_stuck(self):
        wait = invite_mail.attempt(invite_id, mail_round, self.request.retries)
    if wait is not None:
        raise self.retry(args=(invite_id, mail_round + 1), countdown=wait)


@shared_task(time_limit=PURGE_TIME_LIMIT_S)
def purge_deleted() -> None:
    """What was deleted and is past its purge_after, in every organization. Beat
    calls this daily; `manage.py purge` runs it now."""
    # One transaction's statements may take all the task has.
    with statements_timed_out(connection, PURGE_TIME_LIMIT_S * 1000):
        summary = purge.run()
    if summary.failed:
        raise RuntimeError(f"purge failed for {'; '.join(summary.failed)}")
