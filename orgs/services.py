"""Organizations: their slugs, creating one with its schema, their settings. No HTTP
in here. Memberships are in members.py, the template and cloning in schemas.py.
"""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import cast

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, OperationalError, connection, transaction
from psycopg import errors

from core.db import violated_constraint

from . import origins as status_origins
from . import schemas, slugs
from .errors import InvalidSlug, InvalidStatusOrigins, OrganizationsBusy, SlugTaken
from .models import Organization
from .tenancy import in_public

SLUG_CONSTRAINTS = {"uq_organization_slug", "uq_organization_schema_name"}

log = logging.getLogger(__name__)


def check_slug(slug: str) -> None:
    """Refuse a slug before it reaches any SQL: it becomes a schema name."""
    problem = slugs.problem(slug)
    if problem is not None:
        raise InvalidSlug(problem)


def create_organization(name: str, slug: str) -> Organization:
    """The row and its schema cloned from the template. In the caller's transaction
    if there is one: a later failure there takes the schema back too."""
    check_slug(slug)
    with in_public(), transaction.atomic(), bounded_lock_waits():
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock_shared(%s)", [schemas.TEMPLATE_LOCK]
            )
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [schemas.CLONE_LOCK])
        schemas.check_template()
        org = _insert(name, slug)
        org.create_schema(verbosity=0)
        schemas.restore_constraint_names(org.schema_name)
    return org


@contextmanager
def bounded_lock_waits() -> Iterator[None]:
    """Until the end of the caller's transaction, a wait for a lock longer than
    PULSE_SIGNUP_LOCK_TIMEOUT_MS raises OrganizationsBusy, a 503."""
    assert connection.in_atomic_block, "set_config(..., true) lasts one transaction"
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config('lock_timeout', %s, true)",
                [f"{settings.PULSE_SIGNUP_LOCK_TIMEOUT_MS}ms"],
            )
        yield
    except OperationalError as exc:
        if isinstance(exc.__cause__, errors.LockNotAvailable):
            raise OrganizationsBusy from exc
        raise


def _insert(name: str, slug: str) -> Organization:
    org = Organization(name=name, slug=slug, schema_name=slugs.schema_name(slug))
    try:
        with transaction.atomic():
            org.save(verbosity=0)
    except ValidationError as exc:
        # django-tenants checks the schema name before it inserts: taken by an
        # organization, or a schema of that name exists. Races reach the constraint.
        raise SlugTaken(slug) from exc
    except IntegrityError as exc:
        if violated_constraint(exc) in SLUG_CONSTRAINTS:
            raise SlugTaken(slug) from exc
        raise
    return org


def active_tenants() -> list[Organization]:
    """Every organization's tenant, oldest first."""
    return list(Organization.objects.active().order_by("id"))


def change_status_origins(org: Organization, origins: object) -> None:
    """Replace the organization's list, or refuse it whole, naming the first bad entry.
    Logged with how many, not which: what a member types stays out of the log."""
    problem = status_origins.first_problem(origins)
    if problem is not None:
        raise InvalidStatusOrigins(problem)
    listed = cast(list[str], origins)  # first_problem found a list of strings
    Organization.objects.filter(pk=org.pk).update(status_origins=listed)
    org.status_origins = listed
    log.info("status origins of %s changed: %d listed", org.slug, len(listed))


def allows_origin(schema: str, origin: str) -> bool:
    """Whether the organization of this schema lists this origin, read afresh: a
    removed one is refused from the next request on. One query, none for an origin
    that could never be listed (null, or anything malformed)."""
    if status_origins.problem(origin) is not None:
        return False
    listed = Organization.objects.filter(
        schema_name=schema, status_origins__contains=[origin]
    )
    return bool(listed.exists())
