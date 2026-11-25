"""Celery tasks of accounts: beat calls them in public, where the sessions are."""

from celery import shared_task

from . import services


@shared_task
def delete_ended_sessions() -> int:
    """Daily: delete the sessions that ended more than 30 days ago. Safe to run twice."""
    return services.delete_ended_sessions()
