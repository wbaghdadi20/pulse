"""make seed: two development organizations with an owner each; in acme one account
per kind of power, team ERP, shop's monitors and flaky (docs/design, Q9)."""

import re
from pathlib import Path

import pytest
from django.core.management import CommandError, call_command
from django_tenants.utils import schema_exists

from accounts.models import User
from monitors.models import Check, Monitor
from orgs.management.commands import seed_demo
from orgs.models import Membership
from teams.models import Team, TeamMember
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
    assert owner_problems() == []


def test_shops_monitors_are_public_in_acme_in_no_team_with_its_owner_as_contact(
    seeded, acme, globex
):
    owner = Membership.objects.get(user__email="owner@acme.test")

    with acme:
        assert sorted(
            Monitor.objects.filter(is_public=True).values_list("name", "contact_id")
        ) == [("shop", owner.pk), ("shop deep", owner.pk)]
    with globex:
        assert not Monitor.objects.exists()


def test_acme_has_one_account_per_kind_of_power_with_known_passwords(seeded, acme):
    people = Membership.objects.filter(organization=acme).select_related("user")

    assert sorted((p.user.email, p.role) for p in people if p.user) == [
        ("admin@acme.test", "admin"),
        ("dev@acme.test", "member"),
        ("lead@acme.test", "member"),
        ("member@acme.test", "member"),
        ("owner@acme.test", "owner"),
    ]
    for person in people:
        assert person.user is not None
        name = person.user.email.removesuffix("@acme.test")
        password = (
            "acme demo passphrase"
            if name == "owner"
            else f"acme {name} demo passphrase"
        )
        assert person.user.check_password(password)


def test_erp_has_its_lead_and_its_member_and_nobody_leads_two_teams(seeded, acme):
    with acme:
        (erp,) = Team.objects.all()
        people = sorted(
            TeamMember.objects.filter(team=erp).values_list(
                "membership__user__email", "role"
            )
        )

    assert erp.name == "ERP"
    assert people == [("dev@acme.test", "member"), ("lead@acme.test", "lead")]


def test_flaky_is_erps_private_monitor_with_dev_as_its_contact(seeded, acme):
    dev = Membership.objects.get(user__email="dev@acme.test")

    with acme:
        flaky = Monitor.objects.select_related("team").get(name="flaky")
        assert (flaky.url, flaky.team.name if flaky.team else None) == (
            "http://flaky:8000/",
            "ERP",
        )
        assert (flaky.is_public, flaky.contact_id) == (False, dev.pk)
        assert Monitor.objects.filter(team=None).count() == 2


def test_globex_has_its_owner_only_and_nothing_else(seeded, globex):
    assert list(
        Membership.objects.filter(organization=globex).values_list(
            "user__email", "role"
        )
    ) == [("owner@globex.test", "owner")]
    with globex:
        assert not Team.objects.exists()


def test_each_account_meets_the_rows_of_the_role_table_it_is_for(
    seeded, acme, fake_check
):
    with acme:
        flaky = Monitor.objects.get(name="flaky")
        shop = Monitor.objects.get(name="shop")

    def logged_in(name: str):
        return client_for(User.objects.get(email=f"{name}@acme.test"))

    dev, member, lead = logged_in("dev"), logged_in("member"), logged_in("lead")

    assert dev.post(f"/monitors/{flaky.pk}/check/").status_code == 200
    assert dev.delete(f"/monitors/{flaky.pk}/").status_code == 403
    assert dev.patch(f"/monitors/{shop.pk}/", {"interval_s": 60}).status_code == 403
    assert member.get(f"/monitors/{flaky.pk}/").status_code == 200
    assert member.post(f"/monitors/{flaky.pk}/check/").status_code == 403
    assert lead.delete(f"/monitors/{flaky.pk}/").status_code == 204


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
    assert schema_exists(owner.organization.schema_name)
    dev = Membership.objects.get(user__email="dev@initech.test")
    with owner.organization:
        assert sorted(Monitor.objects.values_list("name", "contact_id")) == [
            ("flaky", dev.pk),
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
        assert Monitor.objects.filter(contact=None).count() == 2
        assert Check.objects.count() == 50


def test_seed_checks_refuses_an_organization_that_does_not_exist(db):
    with pytest.raises(CommandError, match="No organization 'nope': make seed first"):
        call_command("seed_checks", "--org", "nope")
