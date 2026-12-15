"""Every lookup of an organization by slug, public id or schema, as four that are
never mixed (docs/adr/0033): where a URL leads, whether sign-up may give a slug, an
organization in any state for operators, and the active organization a schema
serves, read fresh for an API key's request.

Two more are outside Python, in raw SQL by slug: `make explain` (Makefile) and
loadtest/compare.py.
"""

import uuid

from django.http import HttpRequest

from . import slugs
from .models import Organization
from .tenancy import request_schema


def routable(slug: str) -> Organization | None:
    """The organization /t/<slug>/ leads to: active ones only, never a deleted one."""
    org: Organization | None = (
        Organization.objects.active()
        .filter(slug=slug)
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
    """Whether the organization of this /t/<slug>/ request is deleted since its slug
    was cached, read now: for an answer given before the membership is read."""
    schema = request_schema(request)
    return schema is not None and serving(schema) is None


def slug_is_held(slug: str) -> bool:
    """Reserved, or any organization's, whatever state it is in."""
    return slug in slugs.RESERVED or Organization.objects.filter(slug=slug).exists()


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
