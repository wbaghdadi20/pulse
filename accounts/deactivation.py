"""An operator's deactivation of an account: nobody logs in to it again, and its
memberships end. An account is global, so no organization's admin does this
(docs/adr/0014, amended 2026-12-26)."""

import logging
from dataclasses import dataclass, field
from datetime import datetime

from django.contrib.auth.hashers import make_password
from django.db import transaction
from django.utils import timezone

from orgs import departures, operator_log
from orgs.models import Membership
from orgs.operator_log import OperatorAction
from orgs.tenancy import in_public

from .errors import NoSuchAccount, OwnsOrganizations
from .models import PasswordReset, Session, User

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Deactivated:
    email: str
    # False when an earlier run did it: this one finished what was left.
    now: bool
    sessions_ended: int
    left: list[str] = field(default_factory=list)


def deactivate(
    email: str, operator: str, ran_by: str, now: datetime | None = None
) -> Deactivated:
    """The account closed and its sessions ended in one transaction, then each
    membership ended in one of its own: never one long lock over several
    organizations. Stopped partway, nobody can use the account, and running it again
    ends what is left. OwnsOrganizations while it owns one that is not deleted."""
    now = now or timezone.now()
    with in_public():
        with transaction.atomic():
            user = (
                User.objects.select_for_update(no_key=True)
                .filter(email=User.objects.normalize_email(email))
                .first()
            )
            if user is None:
                raise NoSuchAccount
            _refuse_an_owner(user)
            closed = user.is_active
            sessions = _close(user, operator, ran_by, now) if closed else 0
        if closed:
            log.warning(
                "account deactivated",
                extra={
                    "operator": operator,
                    "ran_by": ran_by,
                    "user_id": user.pk,
                    "sessions_ended": sessions,
                },
            )
        open_ones = (
            Membership.objects.filter(user=user, removed_at__isnull=True)
            .order_by("organization_id")
            .values_list("pk", flat=True)
        )
        left = [departures.end_for_deactivation(pk) for pk in list(open_ones)]
    return Deactivated(
        user.email, closed, sessions, [slug for slug in left if slug is not None]
    )


def _refuse_an_owner(user: User) -> None:
    """Under the account's lock: whoever makes it an owner holds the account first
    (orgs.members.hold_active_account)."""
    owned = Membership.objects.filter(
        user=user,
        removed_at__isnull=True,
        role=Membership.Role.OWNER,
        organization__deleted_at__isnull=True,
    ).order_by("organization__slug")
    slugs = [slug or "" for slug in owned.values_list("organization__slug", flat=True)]
    if slugs:
        raise OwnsOrganizations(slugs)


def _close(user: User, operator: str, ran_by: str, now: datetime) -> int:
    # The password too: the previous release does not read is_active, and a rollback
    # runs it.
    User.objects.filter(pk=user.pk).update(
        is_active=False, password=make_password(None)
    )
    ended = Session.objects.filter(
        user_id=user.pk, revoked_at__isnull=True, expires_at__gt=now
    ).update(revoked_at=now)
    PasswordReset.objects.filter(user_id=user.pk).delete()
    operator_log.record(
        operator,
        OperatorAction.USER_DEACTIVATED,
        organization=None,
        changes={"user_id": user.pk, "sessions_ended": ended},
        ran_by=ran_by,
    )
    return ended
