"""Organizations, their schemas and memberships. No HTTP in here.

A new organization's schema is cloned from a template schema that `make migrate`
keeps up to date, inside the caller's transaction: why, docs/adr/0026.
"""

import logging
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import cache
from typing import LiteralString, cast

from django.apps import apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import IntegrityError, OperationalError, connection, transaction
from django.db.migrations.loader import MigrationLoader
from django.db.models import QuerySet
from psycopg import errors, sql

from accounts.models import User, session_is_open
from core.db import violated_constraint

from . import origins as status_origins
from . import slugs
from .errors import (
    InvalidSlug,
    InvalidStatusOrigins,
    NotAnActiveMember,
    OrganizationsBusy,
    SlugTaken,
    TemplateNotReady,
)
from .models import Membership, Organization
from .tenancy import PUBLIC_SCHEMA, current_schema, in_organization, in_public

TEMPLATE_SCHEMA: str = settings.TENANT_BASE_SCHEMA
SLUG_CONSTRAINTS = {"uq_organization_slug", "uq_organization_schema_name"}
# Held exclusively while the template is migrated and shared by every clone, so the
# template is never copied while a migration of it is running.
TEMPLATE_LOCK = 7_011_984
# Held exclusively by every clone, after TEMPLATE_LOCK: organizations are created
# one at a time, waiting on this one lock (docs/adr/0026).
CLONE_LOCK = 7_011_985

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
            cursor.execute("SELECT pg_advisory_xact_lock_shared(%s)", [TEMPLATE_LOCK])
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [CLONE_LOCK])
        check_template()
        org = _insert(name, slug)
        org.create_schema(verbosity=0)
        restore_constraint_names(org.schema_name)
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


def add_member(org: Organization, user: User, role: Membership.Role) -> Membership:
    return Membership.objects.create(organization=org, user=user, role=role)


def active_tenants() -> list[Organization]:
    """Every organization's tenant, oldest first. Ticket 3 leaves out deleted ones."""
    return list(Organization.objects.exclude(schema_name=PUBLIC_SCHEMA).order_by("id"))


def active_membership(
    user_id: int, schema: str, session_id: uuid.UUID, now: datetime
) -> Membership | None:
    """The user's active membership in the organization of this schema, with the user
    and the organization, while the user's session `session_id` is open at `now`: one
    query, the session joined. Ticket 3 adds `deleted_at IS NULL` here."""
    return (
        Membership.objects.active()
        .select_related("user", "organization")
        .filter(user_id=user_id, organization__schema_name=schema)
        .filter(session_is_open(session_id, now, through="user__sessions__"))
        .first()
    )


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


# The template


def migrate_template(verbosity: int = 0) -> None:
    """Create the template schema if it is missing, then apply what it lacks."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_lock(%s)", [TEMPLATE_LOCK])
    try:
        with connection.cursor() as cursor:
            cursor.execute(_compose("CREATE SCHEMA IF NOT EXISTS {}", TEMPLATE_SCHEMA))
        call_command(
            "migrate_schemas",
            tenant=True,
            schema_name=TEMPLATE_SCHEMA,
            interactive=False,
            verbosity=verbosity,
        )
    finally:
        # migrate_schemas closes its connection when done, which already let go.
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [TEMPLATE_LOCK])


def check_template() -> None:
    """Refuse to clone a template whose tenant-app migrations are not exactly the
    code's. A clone's migrations are recorded from disk without running: from a
    template behind, the schema would lack one; from one ahead, it would hold one
    recorded as not applied, which the next migrate_all fails to apply again."""
    applied = _template_migrations()
    on_disk = _tenant_migrations()
    if applied is None:
        problem = f"No {TEMPLATE_SCHEMA} schema: make migrate"
    elif applied != on_disk:
        problem = (
            f"{TEMPLATE_SCHEMA} lacks {sorted(on_disk - applied)} and has "
            f"{sorted(applied - on_disk)} that this code does not: make migrate, "
            "with the code that is deployed"
        )
    else:
        return
    log.error("organization not created: %s", problem)
    raise TemplateNotReady(problem)


def template_is_current() -> bool:
    return _template_migrations() == _tenant_migrations()


def _template_migrations() -> frozenset[tuple[str, str]] | None:
    """(app, name) of the tenant apps' migrations applied in the template; None if
    it does not exist."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT to_regclass(%s)",
            [_compose("{}.django_migrations", TEMPLATE_SCHEMA)],
        )
        (table,) = cursor.fetchone()
        if table is None:
            return None
        cursor.execute(
            _compose("SELECT app, name FROM {}.django_migrations", TEMPLATE_SCHEMA)
        )
        rows = cursor.fetchall()
    labels = _tenant_app_labels()
    return frozenset((app, name) for app, name in rows if app in labels)


def _tenant_app_labels() -> set[str]:
    return {
        config.label
        for config in apps.get_app_configs()
        if config.name in settings.TENANT_APPS
    }


@cache
def _tenant_migrations() -> frozenset[tuple[str, str]]:
    """(app, name) of every migration of the tenant apps, read from disk once."""
    graph = MigrationLoader(None, ignore_no_migrations=True).graph
    labels = _tenant_app_labels()
    return frozenset(node for node in graph.nodes if node[0] in labels)


# The clone function (pg-clone-schema, inside django-tenants) recreates UNIQUE
# constraints under Postgres's default names (uq_monitor_name -> monitors_name_key).
# The code maps violations to errors by name, so each gets the template's name back.
_RENAMED_CONSTRAINTS = """
SELECT cls.relname, made.conname, orig.conname
FROM pg_constraint orig
JOIN pg_class orig_cls ON orig_cls.oid = orig.conrelid
JOIN pg_namespace orig_ns ON orig_ns.oid = orig.connamespace
JOIN pg_class cls ON cls.relname = orig_cls.relname
JOIN pg_namespace ns ON ns.oid = cls.relnamespace
JOIN pg_constraint made ON made.conrelid = cls.oid
    AND made.contype = orig.contype
    AND pg_get_constraintdef(made.oid) = pg_get_constraintdef(orig.oid)
WHERE orig_ns.nspname = %s AND ns.nspname = %s
    AND orig.contype IN ('u', 'c', 'p', 'x') AND made.conname <> orig.conname
"""


def restore_constraint_names(schema: str) -> int:
    """Give a cloned schema's constraints the template's names. Returns how many."""
    with connection.cursor() as cursor:
        cursor.execute(_RENAMED_CONSTRAINTS, [TEMPLATE_SCHEMA, schema])
        renames = cursor.fetchall()
        for table, made, original in renames:
            cursor.execute(
                _compose(
                    "ALTER TABLE {}.{} RENAME CONSTRAINT {} TO {}",
                    schema,
                    table,
                    made,
                    original,
                )
            )
    return len(renames)


def _compose(template: LiteralString, *identifiers: str) -> str:
    """SQL with each {} an identifier, quoted by psycopg: never an f-string."""
    return sql.SQL(template).format(*map(sql.Identifier, identifiers)).as_string()
