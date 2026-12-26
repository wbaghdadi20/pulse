"""The lookups of an organization by slug or public id, and that nothing else
looks one up that way (orgs/lookup.py, docs/adr/0033)."""

import re
import uuid
from pathlib import Path

import pytest

from orgs import lookup, services, slugs
from orgs.models import Organization
from tests.conftest import mark_deleted, mark_restored

ROOT = Path(__file__).resolve().parent.parent.parent
# filter(slug=...), .get(name=n, public_id=...), exclude(organization__slug__in=...)
# and the like, over one line or several.
BY_SLUG_OR_PUBLIC_ID = re.compile(
    r"\b(?:filter|get|exclude|get_or_create)\([^)]*?"
    r"\b(?:organization__)?(?:slug|public_id)(?:__\w+)?\s*="
)


def test_a_url_leads_to_an_organization_by_its_slug_or_its_public_id(acme, globex):
    assert lookup.routable("acme") == acme
    assert lookup.routable("globex") == globex
    assert lookup.routable_by_public_id(acme.public_id) == acme
    assert lookup.routable_by_public_id(globex.public_id) == globex


def test_no_public_id_leads_to_the_public_row_or_an_unknown_one(db):
    public_row = Organization.objects.get(slug="public")

    assert lookup.routable_by_public_id(public_row.public_id) is None
    assert lookup.routable_by_public_id(uuid.uuid4()) is None


@pytest.mark.parametrize("slug", ["public", "nosuch"])
def test_no_url_leads_to_the_public_row_or_an_unknown_slug(db, slug):
    assert lookup.routable(slug) is None


def test_a_deleted_organization_is_neither_routed_nor_served(acme, globex):
    mark_deleted(acme)

    assert lookup.routable("acme") is None
    assert lookup.routable_by_public_id(acme.public_id) is None
    assert lookup.serving(acme.schema_name) is None
    assert services.active_tenants() == [globex]
    assert lookup.routable("globex") == globex


def test_a_deleted_organization_is_still_found_and_holds_its_slug(acme):
    mark_deleted(acme)

    assert lookup.find(slug="acme") == acme
    assert lookup.find(public_id=acme.public_id) == acme
    assert lookup.slug_is_held("acme")


def test_a_restored_organization_is_routed_and_served_again(acme):
    mark_restored(mark_deleted(acme))

    assert lookup.routable("acme") == acme
    assert lookup.routable_by_public_id(acme.public_id) == acme
    assert lookup.serving(acme.schema_name) == acme


@pytest.mark.parametrize("slug", sorted(slugs.RESERVED))
def test_a_reserved_slug_is_held_though_no_organization_has_it(db, slug):
    assert lookup.slug_is_held(slug)


@pytest.mark.parametrize("slug", ["acme", "globex"])
def test_a_taken_slug_is_held(db, slug):
    assert lookup.slug_is_held(slug)


def test_a_free_slug_is_not_held(db):
    assert not lookup.slug_is_held("initech")


def test_an_organization_is_found_by_its_public_id_or_its_slug(acme):
    assert lookup.find(public_id=acme.public_id) == acme
    assert lookup.find(slug="acme") == acme


def test_the_public_row_is_no_organization_to_find(db):
    assert lookup.find(slug="public") is None


def test_finding_an_unknown_one_finds_none(db):
    assert lookup.find(public_id=uuid.uuid4()) is None
    assert lookup.find(slug="nosuch") is None


@pytest.mark.parametrize(
    "arguments",
    [{}, {"public_id": uuid.uuid4(), "slug": "acme"}],
    ids=["neither", "both"],
)
def test_finding_takes_one_of_the_two(arguments):
    with pytest.raises(TypeError):
        lookup.find(**arguments)


def application_code() -> list[Path]:
    """Every Python file Pulse runs, the tests, the other apps and the migrations
    (history, run once) left out."""
    skipped = {"tests", "shop", "flaky", "catcher", "migrations", ".venv"}
    return [
        path
        for path in ROOT.rglob("*.py")
        if not skipped & set(path.relative_to(ROOT).parts[:-1])
        and not any(part.startswith(".") for part in path.relative_to(ROOT).parts)
    ]


def test_only_orgs_lookup_looks_organizations_up_by_slug_or_public_id():
    allowed = ROOT / "orgs" / "lookup.py"
    found = [
        f"{path.relative_to(ROOT)}: {match.group(0)}"
        for path in application_code()
        if path != allowed
        for match in BY_SLUG_OR_PUBLIC_ID.finditer(path.read_text())
    ]

    assert found == []


def test_the_scan_would_find_one():
    """Else an empty list above would prove nothing."""
    assert (ROOT / "orgs" / "lookup.py") in application_code()
    assert BY_SLUG_OR_PUBLIC_ID.search((ROOT / "orgs" / "lookup.py").read_text())
    assert BY_SLUG_OR_PUBLIC_ID.search("Organization.objects.get(\n    slug=slug)")
    assert BY_SLUG_OR_PUBLIC_ID.search(
        "Membership.objects.filter(organization__slug=s)"
    )
    assert not BY_SLUG_OR_PUBLIC_ID.search("qs.order_by('organization__slug')")
