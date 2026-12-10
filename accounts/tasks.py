from celery import shared_task

from . import recovery, services


@shared_task
def delete_ended_sessions() -> int:
    return services.delete_ended_sessions()


@shared_task
def delete_old_account_events() -> int:
    return services.delete_old_account_events()


@shared_task
def delete_old_recovery_proofs() -> int:
    return recovery.delete_old()
