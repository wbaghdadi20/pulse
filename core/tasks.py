from celery import shared_task

from . import mail


@shared_task
def delete_old_outgoing_mail() -> int:
    return mail.delete_old()
