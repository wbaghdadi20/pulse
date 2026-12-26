"""The purge of an organization and the release of its slug (ticket 48, docs/adr/0059
Part 4): past its purge_after, its schema is dropped, its people go and its row is
kept with ids, dates and the slug, held PULSE_SLUG_REUSE_DAYS, then released. Each
starts in public, as the worker and manage.py do; the races are in
test_organization_purge_races.py."""

import logging
from datetime import timedelta
from io import StringIO
from typing import Any

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from accounts.services import signup
from core.db import database_clock
from monitors import status_page
from orgs import middleware, purge, services
from orgs.errors import OrganizationGone, SlugTaken
from orgs.models import Invite, Membership, OperatorEvent, Organization
from orgs.operator_log import OperatorAction
from orgs.policy import SecondFactor
from orgs.slug_holds import HELD_FOR_EVER
from tests.conftest import (
    TenantClient,
    client_for,
    create_monitor,
    mark_deleted,
    mark_past_grace,
    mark_purged,
    mark_restored,
    token_for,
)

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

PASSWORD = "correct horse battery"
OWNER = "initech-owner@example.com"
NOT_FOUND = {"detail": "Not found."}


def has_schema(name: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regnamespace(%s) IS NOT NULL", [name])
        found: bool = cursor.fetchone()[0]
    return found


def has_release_row(name: str) -> bool:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT EXISTS (SELECT FROM public.schema_releases WHERE schema_name = %s)",
            [name],
        )
        found: bool = cursor.fetchone()[0]
    return found


def kept(org: Organization) -> dict[str, Any]:
    """Every column of the row as the database holds it."""
    return Organization.objects.filter(pk=org.pk).values().get()


@pytest.fixture
def initech(db) -> Organization:
    """A deleted organization past its purge_after, with an owner, an invite and a
    monitor in its schema."""
    org = services.create_organization("Initech", "initech", by="test")
    owner = User.objects.create_user(OWNER, PASSWORD)
    Membership.objects.create(organization=org, user=owner, role=Membership.Role.OWNER)
    Invite.objects.create(
        organization=org,
        email="invited@example.com",
        role=Membership.Role.MEMBER,
        created_at=timezone.now(),
        expires_at=timezone.now() + timedelta(days=7),
    )
    with org:
        create_monitor(None)
    flush_deferred_checks()
    return mark_past_grace(org)


def flush_deferred_checks() -> None:
    """A table with checks still pending in this transaction cannot be dropped: in
    production the rows were committed long before."""
    with connection.cursor() as cursor:
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def run(caplog: pytest.LogCaptureFixture | None = None) -> purge.Summary:
    if caplog is not None:
        caplog.set_level(logging.INFO, logger="orgs.purge")
    return purge.run()


# --- one organization ------------------------------------------------------------------


def test_past_its_purge_after_its_schema_and_people_go_and_its_row_stays(initech):
    schema, public_id = initech.schema_name, initech.public_id

    summary = run()

    assert (summary.purged["organization"], summary.failed) == (1, [])
    assert not has_schema(schema)
    assert not has_release_row(schema)
    assert not Membership.objects.filter(organization_id=initech.pk).exists()
    assert not Invite.objects.filter(organization_id=initech.pk).exists()
    row = kept(initech)
    assert (row["public_id"], row["schema_name"], row["slug"]) == (
        public_id,
        schema,
        "initech",
    )
    assert (row["name"], row["created_at"], row["delete_reason"]) == ("", None, None)
    assert row["purged_at"] is not None
    assert row["slug_held_until"] == row["purged_at"] + timedelta(days=90)
    assert row["slug_released_at"] is None


def test_the_hold_follows_the_setting_from_the_purge(initech, settings):
    settings.PULSE_SLUG_REUSE_DAYS = 30

    run()

    row = kept(initech)
    assert row["slug_held_until"] == row["purged_at"] + timedelta(days=30)


def test_still_in_its_grace_period_or_active_nothing_is_purged(initech, acme):
    mark_deleted(initech)

    summary = run()

    assert summary.purged["organization"] == 0
    assert has_schema(initech.schema_name)
    assert kept(initech)["purged_at"] is None
    assert has_schema(acme.schema_name)


def test_other_organizations_are_left_as_they_were(initech, acme, globex):
    with acme:
        ours = create_monitor()
    with globex:
        theirs = create_monitor(None)

    run()

    for org, monitor in ((acme, ours), (globex, theirs)):
        assert kept(org)["purged_at"] is None
        with org:
            monitor.refresh_from_db()
    assert Membership.objects.filter(organization=acme).exists()


def test_its_former_members_still_log_in(initech):
    run()

    response = APIClient().post("/login", {"email": OWNER, "password": PASSWORD})

    assert response.status_code == 200, response.content
    assert User.objects.filter(email=OWNER).exists()


def test_the_purge_is_written_to_the_operator_log_and_logged(initech, caplog):
    deleted_at, purge_after = initech.deleted_at, initech.purge_after

    run(caplog)

    (event,) = OperatorEvent.objects.filter(
        organization_id=initech.pk, action=OperatorAction.ORGANIZATION_PURGED
    )
    row = kept(initech)
    assert event.actor == "purge"
    assert event.changes == {
        "deleted_at": deleted_at.isoformat(),
        "purge_after": purge_after.isoformat(),
        "purged_at": row["purged_at"].isoformat(),
        "slug_held_until": row["slug_held_until"].isoformat(),
        "memberships": 1,
        "invites": 1,
    }
    assert (
        f"purged organization {initech.public_id} (initech): memberships 1, invites 1"
        in caplog.text
    )
    assert "Initech" not in caplog.text


def test_running_it_twice_changes_nothing_more(initech):
    run()
    before = kept(initech), OperatorEvent.objects.count()

    summary = run()

    assert (summary.purged["organization"], summary.released) == (0, 0)
    assert (kept(initech), OperatorEvent.objects.count()) == before


def test_its_status_page_leaves_the_cache_with_the_commit(
    initech, django_capture_on_commit_callbacks
):
    with initech:
        cache.set(status_page.cache_key(), ({"monitors": []}, "etag"))

    with django_capture_on_commit_callbacks(execute=True):
        run()

    with initech:
        assert cache.get(status_page.cache_key()) is None


def test_its_restore_after_the_purge_answers_as_an_unknown_one(initech):
    run()
    owner = User.objects.get(email=OWNER)

    with pytest.raises(OrganizationGone):
        services.restore_organization(
            owner, "initech", factor=SecondFactor.PROVEN, recent_password=True
        )


def test_the_public_tenant_s_row_is_never_purged(initech, caplog):
    public = Organization.objects.get(schema_name="public")
    mark_past_grace(public)

    summary = run(caplog)

    assert has_schema("public")
    assert kept(public)["purged_at"] is None
    assert summary.failed == []
    assert summary.purged["organization"] == 1


def test_a_schema_that_is_not_its_own_is_never_dropped(initech, caplog, monkeypatch):
    """ck_organization_schema_name_is_id keeps such a row out of the database: the
    purge checks again before it drops anything."""
    monkeypatch.setattr(
        "orgs.purge.schemas.schema_name", lambda pk: "org_somewhere_else"
    )

    summary = run(caplog)

    assert summary.failed == [f"organization {initech.public_id} (initech)"]
    assert has_schema(initech.schema_name)
    assert kept(initech)["purged_at"] is None
    assert "its schema is not org_<id>" in caplog.text
    assert initech.schema_name not in caplog.text


def test_a_tenant_table_in_public_stops_every_drop(initech, caplog):
    with connection.cursor() as cursor:
        cursor.execute("CREATE TABLE public.monitors (id bigint)")

    summary = run(caplog)

    assert summary.failed == [f"organization {initech.public_id} (initech)"]
    assert has_schema(initech.schema_name)
    assert kept(initech)["purged_at"] is None
    assert "public holds monitors" in caplog.text


def test_a_failure_after_the_drop_leaves_it_whole_and_the_next_run_purges_it(
    initech, monkeypatch, caplog
):
    def fail(*args: object, **kwargs: object) -> None:
        raise RuntimeError("disk full")

    with monkeypatch.context() as patched:
        patched.setattr("orgs.purge.operator_log.record", fail)
        summary = run(caplog)

    assert summary.failed == [f"organization {initech.public_id} (initech)"]
    assert has_schema(initech.schema_name)
    assert Membership.objects.filter(organization_id=initech.pk).exists()
    assert kept(initech)["purged_at"] is None
    assert f"purge of organization {initech.public_id} (initech) failed" in caplog.text

    assert run().purged["organization"] == 1
    assert not has_schema(initech.schema_name)


def test_one_failing_organization_does_not_stop_the_next(initech, monkeypatch):
    other = mark_past_grace(services.create_organization("Hooli", "hooli", by="test"))
    real = purge.drop_schema

    def fail_for_initech(org: Organization) -> bool:
        if org.pk == initech.pk:
            raise RuntimeError("disk full")
        return real(org)

    monkeypatch.setattr(purge, "drop_schema", fail_for_initech)

    summary = run()

    assert summary.failed == [f"organization {initech.public_id} (initech)"]
    assert kept(other)["purged_at"] is not None


def test_the_oldest_purge_after_goes_first(initech):
    other = mark_past_grace(services.create_organization("Hooli", "hooli", by="test"))
    Organization.objects.filter(pk=other.pk).update(
        purge_after=initech.purge_after - timedelta(hours=1)
    )

    due = [org.pk for org in purge.organizations_due()]

    assert due == [other.pk, initech.pk]


# --- the slug's hold and release -------------------------------------------------------


def test_lowering_the_setting_after_the_purge_keeps_the_hold_given(initech, settings):
    run()
    given = kept(initech)["slug_held_until"]
    settings.PULSE_SLUG_REUSE_DAYS = 30

    run()

    assert kept(initech)["slug_held_until"] == given


def test_a_slug_held_for_ever_before_the_purge_stays_held_and_is_never_released(
    initech,
):
    Organization.objects.filter(pk=initech.pk).update(slug_held_until=HELD_FOR_EVER)

    run()
    summary = run()

    row = kept(initech)
    assert row["purged_at"] is not None
    assert (row["slug_held_until"], row["slug"]) == (HELD_FOR_EVER, "initech")
    assert summary.released == 0


def past_its_hold(org: Organization) -> Organization:
    mark_purged(org)
    Organization.objects.filter(pk=org.pk).update(
        slug_held_until=database_clock() - timedelta(seconds=1)
    )
    return org


def test_the_first_run_after_the_hold_releases_the_slug(initech, caplog):
    past_its_hold(initech)

    summary = run(caplog)

    row = kept(initech)
    assert summary.released == 1
    assert (row["slug"], row["slug_released_at"] is not None) == (None, True)
    assert f"slug of organization {initech.public_id} released" in caplog.text
    assert "initech" not in caplog.text.replace(str(initech.public_id), "")


def test_a_slug_still_held_is_not_released(initech):
    mark_purged(initech)

    summary = run()

    assert (summary.released, kept(initech)["slug"]) == (0, "initech")


def test_releasing_twice_changes_nothing_more(initech):
    past_its_hold(initech)
    run()
    before = kept(initech)

    summary = run()

    assert (summary.released, kept(initech)) == (0, before)


def test_during_the_hold_its_slug_is_taken_at_sign_up(initech, open_signup):
    run()

    with pytest.raises(SlugTaken):
        signup("new@example.com", PASSWORD, "New Initech", "initech")


def test_once_released_its_slug_signs_up_a_new_organization(initech, open_signup):
    past_its_hold(initech)
    run()

    membership = signup("new@example.com", PASSWORD, "New Initech", "initech")

    new = membership.organization
    assert (new.slug, new.purged_at) == ("initech", None)
    assert new.pk != initech.pk
    assert new.public_id != initech.public_id
    assert new.schema_name != initech.schema_name
    assert has_schema(new.schema_name)


def test_a_slug_due_for_release_does_not_answer_the_sign_up_s_first_check(initech):
    """The release is about to take it: the unique constraint decides, waiting for
    a release in progress (test_organization_purge_races.py)."""
    from orgs import lookup

    past_its_hold(initech)

    assert not lookup.slug_is_held("initech")
    Organization.objects.filter(pk=initech.pk).update(
        slug_held_until=database_clock() + timedelta(minutes=1)
    )
    assert lookup.slug_is_held("initech")


# --- the switch ------------------------------------------------------------------------


def test_switched_off_it_purges_and_releases_nothing_and_says_so(
    initech, settings, caplog
):
    other = past_its_hold(
        mark_past_grace(services.create_organization("Hooli", "hooli", by="test"))
    )
    settings.PULSE_PURGE_ENABLED = False
    before = kept(initech), kept(other)

    with CaptureQueriesContext(connection) as queries:
        summary = run(caplog)

    assert (kept(initech), kept(other)) == before
    assert has_schema(initech.schema_name)
    assert not [q for q in queries if q["sql"].startswith(("DELETE", "UPDATE", "DROP"))]
    assert (
        f"purge off: organization {initech.public_id} (initech) left as it is"
        in caplog.text
    )
    assert f"purge off: slug of organization {other.public_id} not released" in (
        caplog.text
    )
    assert summary.released == 0


# --- the dry run -----------------------------------------------------------------------


def test_the_dry_run_names_each_organization_and_slug_and_changes_nothing(initech):
    other = past_its_hold(
        mark_past_grace(services.create_organization("Hooli", "hooli", by="test"))
    )
    before = kept(initech), kept(other)
    out = StringIO()

    with CaptureQueriesContext(connection) as queries:
        call_command("purge_dry_run", stdout=out)

    lines = out.getvalue().splitlines()
    assert lines[0] == (
        f"organization {initech.public_id} (initech): purge_after "
        f"{initech.purge_after.isoformat()}, purge; monitors 1, checks 0"
    )
    held = kept(other)["slug_held_until"]
    assert lines[1] == (
        f"slug hooli of organization {other.public_id}: slug_held_until "
        f"{held.isoformat()}, release"
    )
    assert lines[-1] == "1 object past its purge_after, 1 slug past its hold"
    assert (kept(initech), kept(other)) == before
    sql = [q["sql"] for q in queries]
    assert not [s for s in sql if "FOR UPDATE" in s or "advisory" in s]
    assert not [s for s in sql if s.startswith(("DELETE", "INSERT", "UPDATE", "DROP"))]


# --- a process that served it before ---------------------------------------------------


def test_a_process_that_served_it_answers_404_after_the_purge(
    initech, django_capture_on_commit_callbacks
):
    owner = User.objects.get(email=OWNER)
    token = token_for(owner)
    mark_restored(initech)
    by_id = f"/s/{initech.public_id}/status"
    assert TenantClient("initech").get("/status").status_code == 200  # routed now
    assert TenantClient("initech").get(by_id).status_code == 200
    mark_past_grace(initech)

    with django_capture_on_commit_callbacks(execute=True):
        run()

    with_token = TenantClient("initech")
    with_token.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    for client, path in (
        (TenantClient("initech"), "/status"),
        (TenantClient("initech"), by_id),
        (TenantClient("initech"), f"{by_id}/live"),
        (TenantClient("initech"), "/monitors/"),
        (with_token, "/monitors/"),
    ):
        response = client.get(path)
        assert (response.status_code, response.json()) == (404, NOT_FOUND), path


def test_after_the_release_it_serves_the_new_holder_from_the_first_request(
    initech, open_signup, monkeypatch
):
    mark_restored(initech)
    assert TenantClient("initech").get("/status").status_code == 200  # routed now
    past_its_hold(mark_past_grace(initech))
    run()
    membership = signup("new@example.com", PASSWORD, "New Initech", "initech")
    later = middleware.clock() + middleware.SLUG_CACHE_SECONDS
    monkeypatch.setattr(middleware, "clock", lambda: later)

    assert membership.user is not None
    response = client_for(membership.user, "initech").get("/")

    assert response.status_code == 200, response.content
    assert response.json()["organization_id"] == str(membership.organization.public_id)


def test_after_the_release_the_slugs_status_is_the_new_holders_and_the_ids_is_a_404(
    initech, open_signup, monkeypatch, django_capture_on_commit_callbacks
):
    """An embedded page never shows a stranger's status (docs/adr/0033)."""
    mark_restored(initech)
    by_id, anyone = f"/s/{initech.public_id}/status", TenantClient("initech")
    assert anyone.get(by_id).status_code == 200  # routed now
    with django_capture_on_commit_callbacks(execute=True):
        with initech:
            status_page.forget_for_deletion()  # as the deletion's commit does
        past_its_hold(mark_past_grace(initech))
        run()
    membership = signup("new@example.com", PASSWORD, "New Initech", "initech")
    with membership.organization:
        create_monitor(membership, name="strangers", is_public=True)

    for later in (0, middleware.SLUG_CACHE_SECONDS):
        now = middleware.clock() + later
        monkeypatch.setattr(middleware, "clock", lambda now=now: now)
        gone = anyone.get(by_id)
        assert (gone.status_code, gone.json()) == (404, NOT_FOUND)
        assert anyone.get(f"{by_id}/live").status_code == 404
    new = f"/s/{membership.organization.public_id}/status"
    for address in ("/t/initech/status", new):
        assert [m["name"] for m in anyone.get(address).json()["monitors"]] == [
            "strangers"
        ]
