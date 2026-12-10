import logging

from celery import shared_task

from orgs.tenancy import in_each_organization

from . import services

log = logging.getLogger(__name__)

# One DELETE of a few hundred rows at most in each organization. Hard only: a soft
# limit's exception would be caught by in_each_organization.
TIME_LIMIT_S = 60


@shared_task(time_limit=TIME_LIMIT_S)
def delete_ended_keys() -> int:
    """The keys revoked or expired more than 90 days ago, in every organization.
    Beat calls this daily."""
    deleted = sum(in_each_organization("delete_ended_keys", services.delete_ended_keys))
    log.info("deleted %d ended API keys", deleted)
    return deleted
