"""Organizations and memberships. No HTTP in here; the template is in template.py."""

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.models import QuerySet

from accounts.models import User, session_is_open
from core.db import lock_not_granted, time_out_lock_waits, violated_constraint

from . import lookup, schemas, slugs, template
from .errors import (
    InvalidSlug,
    NotAnActiveMember,
    OrganizationsBusy,
    SchemaNameTaken,
    SlugTaken,
)
from .models import Membership, Organization
from .tenancy import PUBLIC_SCHEMA, current_schema, in_organization, in_public

SLUG_CONSTRAINTS = {"uq_organization_slug"}

log = logging.getLogger(__name__)


def check_slug(slug: str) -> None:
    problem = slugs.problem(slug)
    if problem is not None:
        raise InvalidSlug(problem)


def create_organization(name: str, slug: str) -> Organization:
    """The row and its schema cloned from the template. In the caller's transaction
    if there is one: a later failure there takes the schema back too."""
    check_slug(slug)
    with in_public():
        # Most taken slugs answer here, without waiting for the clone lock; a race
        # still meets uq_organization_slug.
        if lookup.slug_is_held(slug):
            raise SlugTaken(slug)
        with transaction.atomic(), bounded_lock_waits():
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock_shared(%s)", [template.TEMPLATE_LOCK]
                )
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(%s)", [template.CLONE_LOCK]
                )
            template.check_template()
            org = _insert(name, slug)
            org.create_schema(verbosity=0)
            template.restore_constraint_names(org.schema_name)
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


def add_member(org: Organization, user: User, role: Membership.Role) -> Membership:
    return Membership.objects.create(organization=org, user=user, role=role)


def active_tenants() -> list[Organization]:
    """Every organization's tenant, oldest first."""
    return list(Organization.objects.exclude(schema_name=PUBLIC_SCHEMA).order_by("id"))


def active_membership(
    user_id: int, schema: str, session_id: uuid.UUID, now: datetime
) -> Membership | None:
    """The user's active membership in the organization of this schema, with the user
    and the organization, while the user's session `session_id` is open at `now`: one
    query, the session joined."""
    return (
        Membership.objects.active()
        .select_related("user", "organization")
        .filter(user_id=user_id, organization__schema_name=schema)
        .filter(session_is_open(session_id, now, through="user__sessions__"))
        .first()
    )


def memberships_of(user: User) -> QuerySet[Membership]:
    """The user's active memberships with their organizations, by name: one query."""
    return (
        Membership.objects.active()
        .select_related("organization")
        .filter(user=user)
        .order_by("organization__name", "organization__slug")
    )


def require_active_member(membership_id: int) -> None:
    """Refuse a membership that is not active in the organization the connection is in.

    Tenant rows reference memberships without a database constraint (no foreign key
    crosses schemas), so every service that stores one calls this first.
    """
    if (
        not in_organization()
        or not Membership.objects.active()
        .filter(pk=membership_id, organization__schema_name=current_schema())
        .exists()
    ):
        raise NotAnActiveMember(membership_id)


def has_tables_from_before_organizations() -> bool:
    """v0.1.0 kept monitors in public; since organizations, only their schemas do."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.monitors') IS NOT NULL")
        found: bool = cursor.fetchone()[0]
    return found
