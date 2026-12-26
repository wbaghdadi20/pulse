from celery import shared_task

from . import mail, retention

# Each batch commits on its own: a kill loses the one in progress and the next run
# carries on. Hard only: a soft limit's exception would be caught per organization.
RETENTION_TIME_LIMIT_S = 3600


@shared_task
def delete_old_outgoing_mail() -> int:
    return mail.delete_old()


@shared_task(time_limit=RETENTION_TIME_LIMIT_S)
def apply_retention() -> None:
    retention.run()
