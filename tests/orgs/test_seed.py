"""make seed: two development organizations with an owner, an admin and a member
each, shop's monitors in acme."""

import re
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django_tenants.utils import schema_exists

from accounts.models import User
from monitors.models import Check, Monitor
from orgs.management.commands import seed_demo
from orgs.models import Membership
from tests.conftest import client_for, owner_problems, use_public

ROOT = Path(__file__).resolve().parent.parent.parent

pytestmark = pytest.mark.django_db


@pytest.fixture
def seeded(settings) -> None:
    """Run from public, as manage.py is: the seed has to enter acme itself."""
    settings.DEBUG = True
    use_public()
    call_command("seed_demo", stdout=None)
    call_command("seed_demo", stdout=None)  # again: nothing is added twice


def test_each_development_organization_has_an_owner(seeded):
    owners = Membership.objects.filter(role="owner", user__email__endswith=".test")

    assert sorted(owners.values_list("organization__slug", "user__email")) == [
        ("acme", "owner@acme.test"),
        ("globex", "owner@globex.test"),
    ]


def test_each_has_an_admin_and_a_member_with_known_passwords(seeded):
    people = Membership.objects.filter(user__email__endswith=".test").exclude(
        role="owner"
    )

    assert sorted(people.values_list("organization__slug", "role", "user__email")) == [
        ("acme", "admin", "admin@acme.test"),
        ("acme", "member", "member@acme.test"),
        ("globex", "admin", "admin@globex.test"),
        ("globex", "member", "member@globex.test"),
    ]
    for person in people.select_related("user", "organization"):
        assert person.user is not None
        password = f"{person.organization.slug} {person.role} demo passphrase"
        assert person.user.check_password(password)
    assert owner_problems() == []


def test_the_seeded_member_sees_none_of_shops_monitors_and_the_admin_both(seeded):
    """Both are assigned to the owner."""
    seen = {}
    for role in ("member", "admin"):
        user = User.objects.get(email=f"{role}@acme.test")
        rows = client_for(user).get("/monitors/").json()["results"]
        seen[role] = [row["name"] for row in rows]

    assert seen == {"member": [], "admin": ["shop", "shop deep"]}


def test_shops_monitors_are_public_in_acme_and_assigned_to_its_owner(
    seeded, acme, globex
):
    owner = Membership.objects.get(user__email="owner@acme.test")

    with acme:
        assert sorted(
            Monitor.objects.filter(is_public=True).values_list("name", "assignee_id")
        ) == [("shop", owner.pk), ("shop deep", owner.pk)]
    with globex:
        assert not Monitor.objects.exists()


def test_the_seed_creates_organizations_that_do_not_exist_yet(settings, monkeypatch):
    """Every test database already has acme and globex: these two it has to make."""
    monkeypatch.setattr(
        seed_demo,
        "ORGANIZATIONS",
        [("initech", "Initech", "owner@initech.test", "initech passphrase")],
    )
    monkeypatch.setattr(seed_demo, "DEMO_ORG", "initech")
    settings.DEBUG = True
    use_public()

    call_command("seed_demo", stdout=None)

    owner = Membership.objects.select_related("organization").get(
        user__email="owner@initech.test", role="owner"
    )
    assert owner.organization.slug == "initech"
    assert schema_exists("org_initech")
    assert owner_problems() == []
    with owner.organization:
        assert sorted(Monitor.objects.values_list("name", "assignee_id")) == [
            ("shop", owner.pk),
            ("shop deep", owner.pk),
        ]


def test_the_seed_refuses_to_run_without_debug(settings):
    settings.DEBUG = False

    with pytest.raises(CommandError, match="Development only"):
        call_command("seed_demo", stdout=None)
    assert not Membership.objects.filter(user__email__endswith=".test").exists()


def test_make_seed_runs_this_command():
    makefile = (ROOT / "Makefile").read_text()

    assert re.search(r"^seed:.*\n\t.*manage\.py seed_demo$", makefile, re.M)


def test_seed_checks_fills_the_organization_it_is_given(globex):
    use_public()
    call_command("seed_checks", "--org", "globex", "--count", "50", "--monitors", "2")

    with globex:
        assert Monitor.objects.filter(assignee=None).count() == 2
        assert Check.objects.count() == 50


def test_seed_checks_refuses_an_organization_that_does_not_exist(db):
    with pytest.raises(CommandError, match="No organization 'nope': make seed first"):
        call_command("seed_checks", "--org", "nope")
