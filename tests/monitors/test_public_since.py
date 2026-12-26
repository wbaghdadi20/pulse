"""What the public status page shows is a lead's decision (docs/adr/0035): it lists
only the incidents opened since a monitor was last made public, so a cause a team
member typed while it was private never reaches the page. Who may publish, per
role: tests/orgs/test_route_actions.py."""

import threading
from datetime import datetime, timedelta

import pytest
from django.core.management import call_command
from django.db import connection, transaction
from django.utils import timezone

from accounts.models import User
from monitors import incident_rules, services
from monitors.models import Incident, Monitor
from orgs.errors import RoleNotAllowed
from orgs.models import Membership, Organization
from orgs.policy import Actor, SecondFactor
from teams.models import TeamRole
from tests.conftest import (
    client_for,
    create_monitor,
    create_team,
    delete_with_events,
    membership_of,
)
from tests.monitors.test_timeout_below_interval import wait_until_someone_waits_for_us


def listed(client, monitor: Monitor) -> tuple[str, list[str]]:
    (entry,) = [m for m in client.get("/status").json()["monitors"]]
    assert entry["id"] == monitor.pk
    return entry["state"], [incident["cause"] for incident in entry["incidents"]]


@pytest.mark.django_db
def test_an_incident_opened_while_private_is_not_listed_once_published(api, anon):
    monitor = create_monitor()
    private = incident_rules.open_incident_for(monitor, cause="typed while private")
    incident_rules.resolve_incident(private)

    assert api.patch(f"/monitors/{monitor.pk}/", {"is_public": True}).status_code == 200
    incident_rules.open_incident_for(monitor, cause="since published")

    assert listed(anon, monitor) == ("down", ["since published"])


@pytest.mark.django_db
def test_one_opened_while_private_and_still_open_still_sets_the_state(api, anon):
    monitor = create_monitor()
    incident_rules.open_incident_for(monitor, cause="typed while private")

    api.patch(f"/monitors/{monitor.pk}/", {"is_public": True})

    assert listed(anon, monitor) == ("down", [])


def stored_public_since(pk: int) -> datetime | None:
    return Monitor.objects.values_list("public_since", flat=True).get(pk=pk)


@pytest.mark.django_db
def test_public_since_is_set_by_publishing_and_cleared_by_unpublishing(api):
    before = timezone.now()
    created = api.post(
        "/monitors/",
        {
            "name": "public",
            "url": "http://target:8000/",
            "timeout_s": 5,
            "interval_s": 30,
            "team_id": None,
            "is_public": True,
        },
        format="json",
    )
    pk = created.json()["id"]
    first = stored_public_since(pk)
    assert first is not None and first >= before

    api.patch(f"/monitors/{pk}/", {"is_public": False})
    assert stored_public_since(pk) is None

    again = timezone.now()
    api.patch(f"/monitors/{pk}/", {"is_public": True})
    stamped = stored_public_since(pk)
    assert stamped is not None and stamped >= again

    api.patch(f"/monitors/{pk}/", {"is_public": True, "interval_s": 60})
    assert stored_public_since(pk) == stamped, "already public: not public anew"


@pytest.mark.django_db
@pytest.mark.starts_in_public
def test_the_migration_dates_each_public_monitor_so_the_page_lists_the_same(acme, anon):
    """From its creation, or from its oldest incident if that is older: a seeded
    one, say."""
    call_command(
        "migrate_schemas",
        "monitors",
        "0020_remove_check_ok",
        schema_name=acme.schema_name,
        verbosity=0,
    )
    with acme, connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO monitors (name, url, is_public, method, expected_status,"
            " timeout_s, interval_s, created_at, next_check_at) VALUES"
            " ('seeded', 'http://target:8000/', true, 'GET', 200, 5, 30, now(), now()),"
            " ('new', 'http://target:8000/', true, 'GET', 200, 5, 30, now(), now()),"
            " ('private', 'http://target:8000/', false, 'GET', 200, 5, 30, now(), now())"
        )
        cursor.execute(
            "INSERT INTO incidents (monitor_id, kind, opened_at, resolved_at, cause)"
            " SELECT id, 'availability', now() - interval '10 days',"
            " now() - interval '9 days', 'ten days ago' FROM monitors"
            " WHERE name = 'seeded'"
        )
        # The migration's ALTER TABLE refuses while these rows' foreign keys wait.
        cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    call_command(
        "migrate_schemas", "monitors", schema_name=acme.schema_name, verbosity=0
    )

    with acme:
        dated = dict(Monitor.objects.values_list("name", "public_since"))
        assert dated["seeded"] == Incident.objects.get().opened_at
        assert dated["new"] == Monitor.objects.get(name="new").created_at
        assert dated["private"] is None
        page = anon.get("/status").json()["monitors"]
    causes = {m["name"]: [i["cause"] for i in m["incidents"]] for m in page}
    assert causes == {"new": [], "seeded": ["ten days ago"]}


@pytest.mark.django_db
def test_both_times_come_from_the_database_not_the_api_process(
    anon, membership, monkeypatch
):
    """Two API hosts whose clocks disagree: the one that opens the incident an hour
    ahead, the one that publishes an hour behind."""
    monitor = create_monitor()
    owner = Actor.of(membership, SecondFactor.PROVEN)
    real = timezone.now

    monkeypatch.setattr(timezone, "now", lambda: real() + timedelta(hours=1))
    services.open_incident_by_hand(owner, monitor, cause="typed while private")
    monkeypatch.setattr(timezone, "now", lambda: real() - timedelta(hours=1))
    services.update_monitor(owner, monitor, {"is_public": True})
    monkeypatch.setattr(timezone, "now", real)

    assert listed(anon, monitor) == ("down", [])


# A team member opens an incident, or renames, while a lead publishes the monitor:
# each waits for the other, then is judged on what is committed.


@pytest.fixture
def erp_people(committed):
    """A lead and a member of ERP, and its monitor, committed. The committed fixture
    empties acme's tables after; the accounts are removed here."""
    owner = User.objects.create_user("owner-of-acme@example.com")
    membership_of(owner, role=Membership.Role.OWNER)
    lead, member = (
        membership_of(User.objects.create_user(f"{name}@example.com"))
        for name in ("erin", "dan")
    )
    erp = create_team("ERP", {lead: TeamRole.LEAD, member: TeamRole.MEMBER})
    monitor = create_monitor(lead, name="erp-login", team=erp)
    try:
        yield (
            Actor.of(lead, SecondFactor.PROVEN),
            Actor.of(member, SecondFactor.PROVEN),
            monitor,
        )
    finally:
        Membership.objects.filter(user__email__endswith="@example.com").delete()
        delete_with_events(User.objects.filter(email__endswith="@example.com"))


def in_acme_on_another_connection(work) -> threading.Thread:
    def run() -> None:
        try:
            with Organization.objects.get(slug="acme"):
                work()
        finally:
            connection.close()

    return threading.Thread(target=run)


def published_meanwhile(lead: Actor, monitor: Monitor, then) -> list[object]:
    """`then` on another connection while the lead publishes the monitor, which
    commits once that connection waits for its lock. What `then` raised or gave."""
    outcome: list[object] = []

    def attempt() -> None:
        try:
            outcome.append(then(Monitor.objects.get(pk=monitor.pk)))
        except RoleNotAllowed as refused:
            outcome.append(refused)

    thread = in_acme_on_another_connection(attempt)
    with transaction.atomic():
        services.update_monitor(lead, monitor, {"is_public": True})
        thread.start()
        wait_until_someone_waits_for_us()
    thread.join(timeout=5)
    return outcome


def test_an_incident_opened_by_a_member_while_a_lead_publishes_is_refused(
    erp_people,
):
    lead, member, monitor = erp_people

    (outcome,) = published_meanwhile(
        lead,
        monitor,
        lambda current: services.open_incident_by_hand(member, current, cause="x"),
    )

    assert isinstance(outcome, RoleNotAllowed)
    assert not Incident.objects.exists()


def test_a_rename_by_a_member_while_a_lead_publishes_is_refused(erp_people):
    lead, member, monitor = erp_people

    (outcome,) = published_meanwhile(
        lead,
        monitor,
        lambda current: services.update_monitor(member, current, {"name": "mine"}),
    )

    assert isinstance(outcome, RoleNotAllowed)
    assert Monitor.objects.get(pk=monitor.pk).name == "erp-login"


def test_an_incident_opened_while_a_lead_waits_to_publish_is_never_listed(
    erp_people,
):
    """The other order: the lead's publish starts first, waits for the member's
    lock, and takes its time only once it has the row."""
    lead, member, monitor = erp_people
    opened: list[Incident] = []

    def publish() -> None:
        current = Monitor.objects.get(pk=monitor.pk)
        services.update_monitor(lead, current, {"is_public": True})

    thread = in_acme_on_another_connection(publish)
    with transaction.atomic():
        Monitor.objects.select_for_update().get(pk=monitor.pk)
        thread.start()
        wait_until_someone_waits_for_us()
        opened.append(services.open_incident_by_hand(member, monitor, cause="x"))
    thread.join(timeout=5)

    monitor.refresh_from_db()
    assert monitor.is_public
    assert monitor.public_since is not None
    assert opened[0].opened_at < monitor.public_since
    client = client_for(User.objects.get(email="erin@example.com"))
    assert listed(client, monitor) == ("down", [])
