"""Every lookup of an organization by slug or public id, as three that are never mixed
(docs/adr/0033): where a URL leads, whether sign-up may give a slug, and an
organization in any state for operators.

In raw SQL rather than the ORM, by slug: `make explain` (Makefile) and
loadtest/compare.py.
"""

import uuid

from . import slugs
from .models import Organization
from .tenancy import PUBLIC_SCHEMA


def routable(slug: str) -> Organization | None:
    """The organization /t/<slug>/ leads to: active ones only. "Delete and restore an
    organization" adds `deleted_at IS NULL` here."""
    org: Organization | None = (
        Organization.objects.exclude(schema_name=PUBLIC_SCHEMA)
        .filter(slug=slug)
        .only("id", "public_id", "schema_name", "slug")
        .first()
    )
    return org


def slug_is_held(slug: str) -> bool:
    """Reserved, or any organization's, whatever state it is in."""
    return slug in slugs.RESERVED or Organization.objects.filter(slug=slug).exists()


def find(
    *, public_id: uuid.UUID | None = None, slug: str | None = None
) -> Organization | None:
    """The organization in any state, by exactly one of its public id and slug."""
    if (public_id is None) == (slug is None):
        raise TypeError("find() takes public_id or slug, not both or neither")
    organizations = Organization.objects.exclude(schema_name=PUBLIC_SCHEMA)
    found = (
        organizations.filter(public_id=public_id)
        if public_id is not None
        else organizations.filter(slug=slug)
    )
    org: Organization | None = found.first()
    return org
