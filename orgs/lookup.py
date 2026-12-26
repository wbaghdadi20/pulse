"""Every lookup of an organization by slug, public id or schema, as five that are
never mixed (docs/adr/0033): where a URL leads, by slug or by public id, whether
sign-up may give a slug, an organization in any state for operators, and the active
organization a schema serves, read fresh for an API key's request.

Two more are outside Python, in raw SQL by slug: `make explain` (Makefile) and
loadtest/compare.py.
"""

import uuid

from django.db import DatabaseError, connection
from django.http import HttpRequest
from psycopg import errors

from core.db import ClockTimestamp

from . import slugs
from .models import Organization
from .tenancy import in_public, request_schema


def routable(slug: str) -> Organization | None:
    """The organization /t/<slug>/ leads to: active ones only, never a deleted one."""
    org: Organization | None = (
        Organization.objects.active()
        .filter(slug=slug)
        .only("id", "public_id", "schema_name", "slug")
        .first()
    )
    return org


def routable_by_public_id(public_id: uuid.UUID) -> Organization | None:
    """The organization /s/<public id>/ leads to: active ones only, as `routable`."""
    org: Organization | None = (
        Organization.objects.active()
        .filter(public_id=public_id)
        .only("id", "public_id", "schema_name", "slug")
        .first()
    )
    return org


def serving(schema_name: str) -> Organization | None:
    """The active organization of this schema, read now: not the URL's cached row,
    which may be up to five minutes old, nor one deleted since."""
    org: Organization | None = (
        Organization.objects.active()
        .filter(schema_name=schema_name)
        .only("id", "public_id", "slug", "schema_name", "name", "created_at")
        .first()
    )
    return org


def no_longer_served(request: HttpRequest) -> bool:
    """Whether the organization this request is for is deleted since its address was
    cached, read now: for an answer given before the membership is read."""
    schema = request_schema(request)
    return schema is not None and serving(schema) is None


def slug_is_held(slug: str) -> bool:
    """Reserved, or any organization's, whatever state it is in, unless its hold is
    over: the release takes it next, and a sign-up meeting the release in progress
    waits for it on uq_organization_slug (docs/adr/0059)."""
    if slug in slugs.RESERVED:
        return True
    held: bool = (
        Organization.objects.filter(slug=slug)
        .exclude(purged_at__isnull=False, slug_held_until__lte=ClockTimestamp())
        .exists()
    )
    return held


def find(
    *, public_id: uuid.UUID | None = None, slug: str | None = None
) -> Organization | None:
    """The organization in any state, by exactly one of its public id and slug."""
    if (public_id is None) == (slug is None):
        raise TypeError("find() takes public_id or slug, not both or neither")
    organizations = Organization.objects.any_state()
    found = (
        organizations.filter(public_id=public_id)
        if public_id is not None
        else organizations.filter(slug=slug)
    )
    org: Organization | None = found.first()
    return org


def gone_under(exc: BaseException, schema: str) -> bool:
    """Whether `exc` is a statement that found no table because the organization of
    `schema` was deleted or purged while it ran: no active organization has the
    schema now, or the schema is gone. Postgres skips a dropped schema of
    search_path and public holds no tenant table, so the statement failed instead
    of reading public (docs/adr/0059). A missing table in a live schema is a bug:
    False, as when the answer cannot be read."""
    if not isinstance(exc.__cause__, errors.UndefinedTable):
        return False
    try:
        with in_public(), connection.cursor() as cursor:
            cursor.execute(
                "SELECT to_regnamespace(%s) IS NULL OR NOT EXISTS (SELECT FROM"
                " public.organizations WHERE schema_name = %s AND deleted_at IS NULL)",
                [schema, schema],
            )
            (gone,) = cursor.fetchone()
    except DatabaseError:
        return False
    return bool(gone)
