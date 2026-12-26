"""Organizations. No HTTP in here; memberships are in members.py, the template in
template.py."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from typing import Any

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction

from accounts.models import User
from audit import recording as audit
from audit.actions import Action as Audited
from audit.recording import Target
from core.db import (
    check_at_each_statement,
    database_clock,
    lock_not_granted,
    time_out_lock_waits,
    violated_constraint,
)
from monitors import intervals, status_page
from notifications import deliveries

from . import lookup, members, operator_log, policy, schemas, slugs, template
from .errors import (
    InvalidSlug,
    OrganizationGone,
    OrganizationsBusy,
    RoleNotAllowed,
    SchemaNameTaken,
    SlugTaken,
)
from .models import DELETED_BY_FOREIGN_KEY, DeleteReason, Membership, Organization
from .operator_log import OperatorAction
from .tenancy import in_public, in_schema

SLUG_CONSTRAINTS = {"uq_organization_slug"}

log = logging.getLogger(__name__)


def check_slug(slug: str) -> None:
    problem = slugs.problem(slug)
    if problem is not None:
        raise InvalidSlug(problem)


def create_organization(
    name: str,
    slug: str,
    *,
    by: str,
    owner_user_id: int | None = None,
    ran_by: str = "",
) -> Organization:
    """The row and its schema cloned from the template, and its operator event naming
    `by`, whoever or whatever created it. In the caller's transaction if there is one:
    a later failure there takes the schema back too."""
    check_slug(slug)
    with in_public():
        # Most taken slugs answer here, without waiting for the clone lock; a race
        # still meets uq_organization_slug.
        if lookup.slug_is_held(slug):
            raise SlugTaken(slug)
        with transaction.atomic(), bounded_lock_waits():
            template.lock_for_clone()
            org = _insert(name, slug)
            template.clone_into(org)
            changes: dict[str, object] = {"name": name, "slug": slug}
            if owner_user_id is not None:
                changes["owner_user_id"] = owner_user_id
            operator_log.record(
                by,
                OperatorAction.ORGANIZATION_CREATED,
                organization=org,
                changes=changes,
                ran_by=ran_by,
            )
    return org


@contextmanager
def bounded_lock_waits() -> Iterator[None]:
    """Until the end of the caller's transaction, a wait for a lock longer than
    PULSE_SIGNUP_LOCK_TIMEOUT_MS raises OrganizationsBusy, a 503."""
    assert connection.in_atomic_block, "set_config(..., true) lasts one transaction"
    try:
        time_out_lock_waits(
            connection, settings.PULSE_SIGNUP_LOCK_TIMEOUT_MS, transaction_only=True
        )
        yield
    except OperationalError as exc:
        if lock_not_granted(exc):
            raise OrganizationsBusy from exc
        raise


def _insert(name: str, slug: str) -> Organization:
    with connection.cursor() as cursor:
        cursor.execute("SELECT nextval(pg_get_serial_sequence('organizations', 'id'))")
        (organization_id,) = cursor.fetchone()
    org = Organization(
        id=organization_id,
        name=name,
        slug=slug,
        schema_name=schemas.schema_name(organization_id),
    )
    try:
        with transaction.atomic():
            # The id is set, so without force_insert Django would try an UPDATE first.
            org.save(force_insert=True, verbosity=0)
    except ValidationError as exc:
        # django-tenants checks the schema name before it inserts: taken by an
        # organization, or a schema of that name exists.
        raise _schema_name_taken(org, exc) from exc
    except IntegrityError as exc:
        constraint = violated_constraint(exc)
        if constraint in SLUG_CONSTRAINTS:
            raise SlugTaken(slug) from exc
        if constraint == "uq_organization_schema_name":
            raise _schema_name_taken(org, exc) from exc
        raise
    return org


def _schema_name_taken(org: Organization, cause: Exception) -> SchemaNameTaken:
    problem = f"the schema {org.schema_name} of the new id is taken: {cause}"
    log.error("organization %s not created: %s", org.slug, problem)
    return SchemaNameTaken(problem)


def active_tenants() -> list[Organization]:
    """Every active organization's tenant, oldest first: none that is deleted."""
    return list(Organization.objects.active().order_by("id"))


DELETION = ("deleted_at", "purge_after", "deleted_by", "delete_reason")


def delete_organization(
    caller: Membership,
    *,
    factor: policy.SecondFactor,
    reason: DeleteReason = DeleteReason.DELETED,
) -> Organization:
    """Deleted from the commit on: every request answers as an unknown slug and every
    task stops. Everything in it is kept as it is until `purge_after`, the grace
    period on the database's clock, written once (docs/adr/0061). May be called
    in a transaction that already holds the organization's lock."""
    with transaction.atomic():
        check_at_each_statement(DELETED_BY_FOREIGN_KEY)
        org = members.lock_organization(caller.organization_id)
        if org.deleted_at is not None:
            raise OrganizationGone
        actor = members.require_again(caller, policy.Action.DELETE_ORGANIZATION, factor)
        org.deleted_at = database_clock()
        org.purge_after = org.deleted_at + timedelta(days=settings.PULSE_GRACE_DAYS)
        org.deleted_by_id = actor.user_id
        org.delete_reason = reason
        try:
            org.save(update_fields=DELETION)
        except IntegrityError as exc:
            if violated_constraint(exc) == DELETED_BY_FOREIGN_KEY:
                raise RoleNotAllowed from exc
            raise
        deleted = {
            "deleted_at": org.deleted_at,
            "purge_after": org.purge_after,
            "delete_reason": reason.value,
        }
        with in_schema(org.schema_name):
            audit.record(
                policy.Actor.of(actor, factor),
                Audited.ORGANIZATION_DELETED,
                Target.organization(),
                dict.fromkeys(deleted),
                deleted,
            )
            status_page.forget_for_deletion()
        operator_log.record(
            "api",
            OperatorAction.ORGANIZATION_DELETED,
            organization=org,
            changes=_deletion_of(org),
        )
    members.log_change(
        "organization_deleted",
        actor.user_id,
        f"organization {org.slug}, {reason.value}",
        org,
        reason=reason.value,
    )
    return org


def restore_organization(
    user: User,
    slug: str,
    *,
    factor: policy.SecondFactor,
    recent_password: bool,
) -> Membership:
    """The deleted organization back as it was, by its owner, before `purge_after`
    on the database's clock. Anyone else, and a slug that is unknown, active or past
    its grace period, gets the same 404. Every delivery still waiting ends skipped:
    nothing made before or during the deletion is sent after it (docs/adr/0061). The
    time it was deleted is a gap in its monitors' interval history."""
    if slugs.problem(slug) is not None:
        raise OrganizationGone
    with in_public():
        found = lookup.find(slug=slug)
    if found is None:
        raise OrganizationGone
    with transaction.atomic():
        org: Organization | None = (
            Organization.objects.select_for_update()
            .restorable()
            .filter(pk=found.pk)
            .first()
        )
        caller = None if org is None else _restorer(org, user, factor)
        if org is None or caller is None:
            raise OrganizationGone
        assert org.deleted_at is not None  # restorable() leaves out the others
        actor = policy.Actor.of(caller, factor)
        policy.require(actor, policy.Action.DELETE_ORGANIZATION)
        policy.require_recent_password(
            policy.Action.DELETE_ORGANIZATION,
            policy.Use.RESTORE,
            recent=recent_password,
        )
        deletion = _deletion_of(org)
        before = {
            "deleted_at": org.deleted_at,
            "purge_after": org.purge_after,
            "delete_reason": org.delete_reason,
        }
        stopped = org.deleted_at
        org.deleted_at = org.purge_after = org.deleted_by_id = org.delete_reason = None
        org.save(update_fields=DELETION)
        with in_schema(org.schema_name):
            intervals.resume(stopped, database_clock())
            skipped = deliveries.skip_left_by_deletion()
            audit.record(
                actor,
                Audited.ORGANIZATION_RESTORED,
                Target.organization(),
                before,
                {**dict.fromkeys(before), "deliveries_skipped": len(skipped)},
            )
            status_page.invalidate()
        operator_log.record(
            "api",
            OperatorAction.ORGANIZATION_RESTORED,
            organization=org,
            changes={**deletion, "restored_by_user_id": user.pk},
        )
    members.log_change(
        "organization_restored",
        user.pk,
        f"organization {org.slug}, {len(skipped)} deliveries skipped",
        org,
        deliveries_skipped=len(skipped),
    )
    caller.organization = org
    return caller


def _restorer(
    org: Organization, user: User, factor: policy.SecondFactor
) -> Membership | None:
    """The user's active membership there, if its role may restore: the one who may
    delete it. Anyone else is not told it exists."""
    caller: Membership | None = (
        Membership.objects.active().filter(user=user, organization=org).first()
    )
    if caller is None:
        return None
    try:
        policy.require_role(
            policy.Actor.of(caller, factor), policy.Action.DELETE_ORGANIZATION
        )
    except RoleNotAllowed:
        return None
    return caller


def _deletion_of(org: Organization) -> dict[str, Any]:
    """What the operator log keeps of a deletion: ids and times, never an email."""
    return {
        "reason": org.delete_reason,
        "deleted_at": org.deleted_at,
        "purge_after": org.purge_after,
        "by_user_id": org.deleted_by_id,
    }


def has_tables_from_before_organizations() -> bool:
    """v0.1.0 kept monitors in public; since organizations, only their schemas do."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.monitors') IS NOT NULL")
        found: bool = cursor.fetchone()[0]
    return found
