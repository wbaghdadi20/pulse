from celery import shared_task

from . import services


@shared_task
def delete_ended_sessions() -> int:
    return services.delete_ended_sessions()
