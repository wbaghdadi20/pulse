"""Organizations. No HTTP in here; memberships are in members.py, the template in
template.py."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction

from core.db import lock_not_granted, time_out_lock_waits, violated_constraint

from . import lookup, operator_log, schemas, slugs, template
from .errors import InvalidSlug, OrganizationsBusy, SchemaNameTaken, SlugTaken
from .models import Organization
from .operator_log import OperatorAction
from .tenancy import in_public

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


def has_tables_from_before_organizations() -> bool:
    """v0.1.0 kept monitors in public; since organizations, only their schemas do."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass('public.monitors') IS NOT NULL")
        found: bool = cursor.fetchone()[0]
    return found
