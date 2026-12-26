"""GET /t/<slug>/audit/: who sees which entries, the filters and the pages."""

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from accounts.models import User
from audit.actions import Action
from audit.models import AuditEvent
from orgs.models import Membership
from tests.conftest import (
    client_for,
    client_with_key,
    create_api_key,
    create_monitor,
    delete_with_events,
    membership_of,
)

from .conftest import as_, person

pytestmark = pytest.mark.django_db

ADMIN, OWNER = Membership.Role.ADMIN, Membership.Role.OWNER
AT = datetime(2026, 12, 1, 10, tzinfo=UTC)
FULL_KEYS = [
    "id",
    "at",
    "actor",
    "action",
    "target_type",
    "target_id",
    "subject_email",
    "changes",
    "request_id",
]


def entry(by: Membership | None = None, **fields: Any) -> int:
    """A stored entry: by this person, or by Pulse itself."""
    actor: dict[str, Any] = {"actor_email": "system", "actor_role": "system"}
    if by is not None:
        assert by.user is not None
        actor = {
            "actor_id": by.user_id,
            "actor_email": by.user.email,
            "actor_role": by.role,
        }
    values = {
        "action": Action.TEAM_UPDATED,
        "target_type": "team",
        "target_id": 1,
        "changes": {},
        "at": AT,
    }
    return AuditEvent.objects.create(**actor | values | fields).pk


def ids(client: Any, **query: Any) -> list[int]:
    response = client.get("/audit/", query)
    assert response.status_code == 200, response.content
    return [row["id"] for row in response.json()["results"]]


@pytest.fixture
def alice():
    return person("alice@example.com", OWNER)


@pytest.fixture
def bob():
    return person("bob@example.com", ADMIN)


@pytest.fixture
def carol():
    return person("carol@example.com")


# --- what an entry shows ------------------------------------------------------------


def test_an_entry_shows_who_did_what_to_what_and_when(alice, carol):
    pk = entry(
        alice,
        action=Action.MEMBER_PROMOTED,
        target_type="member",
        target_id=carol.pk,
        subject_email="carol@example.com",
        changes={"role": {"before": "member", "after": "admin"}},
        request_id="req-1",
    )

    response = as_(alice).get("/audit/")

    assert response.json() == {
        "next": None,
        "results": [
            {
                "id": pk,
                "at": "2026-12-01T10:00:00Z",
                "actor": {"email": "alice@example.com", "role": "owner"},
                "action": "member.promoted",
                "target_type": "member",
                "target_id": carol.pk,
                "subject_email": "carol@example.com",
                "changes": {"role": {"before": "member", "after": "admin"}},
                "request_id": "req-1",
            }
        ],
    }
    assert list(response.json()["results"][0]) == FULL_KEYS
    assert response["Cache-Control"] == "no-store"


def test_a_monitors_expected_status_is_named_as_the_monitor_shows_it(alice):
    entry(
        alice,
        changes={
            "expected_status_classes": {"before": ["2xx"], "after": ["2xx", "3xx"]},
            "expected_status_codes": {"before": [], "after": [404]},
            "name": {"before": "a", "after": "b"},
        },
    )

    (shown,) = as_(alice).get("/audit/").json()["results"]

    assert shown["changes"] == {
        "expected_status.classes": {"before": ["2xx"], "after": ["2xx", "3xx"]},
        "expected_status.codes": {"before": [], "after": [404]},
        "name": {"before": "a", "after": "b"},
    }


def test_a_change_made_through_the_api_is_the_newest_entry(alice):
    entry(alice)
    client = as_(alice)
    monitor = create_monitor(name="Payroll", contact=None)

    client.patch(f"/monitors/{monitor.pk}/", {"name": "Pay"}, format="json")

    newest = client.get("/audit/").json()["results"][0]
    assert (newest["action"], newest["target_id"]) == ("monitor.updated", monitor.pk)
    assert newest["changes"] == {"name": {"before": "Payroll", "after": "Pay"}}


# --- who sees what ------------------------------------------------------------------


def test_an_owner_and_an_admin_see_every_entry_a_member_only_their_own(
    alice, bob, carol
):
    by_alice, by_bob, by_carol, by_pulse = (
        entry(alice),
        entry(bob),
        entry(carol),
        entry(None),
    )

    everything = [by_pulse, by_carol, by_bob, by_alice]
    assert ids(as_(alice)) == everything
    assert ids(as_(bob)) == everything
    assert ids(as_(carol)) == [by_carol]


def test_an_entry_about_a_member_is_not_their_own(alice, carol):
    """What an admin did to them is the admins' to show."""
    entry(alice, subject_email="carol@example.com")

    assert ids(as_(carol)) == []


def test_a_member_made_an_admin_sees_every_entry(alice, carol):
    entry(alice)
    assert ids(as_(carol)) == []

    Membership.objects.filter(pk=carol.pk).update(role=ADMIN)

    assert len(ids(as_(carol))) == 1


def test_an_admin_whose_session_proved_no_factor_is_told_so_not_shown_less(alice, bob):
    """Their own entries alone would read as the whole log."""
    entry(bob)

    response = client_for(bob.user, factor="enrolled").get("/audit/")

    assert response.status_code == 403
    assert response.json()["code"] == "mfa_required"


@pytest.mark.parametrize("role", ["admin", "member"])
def test_an_api_key_reads_no_entry(role):
    """Entries hold people's emails, which no key is shown."""
    entry(None)
    _, secret = create_api_key(role=role)

    response = client_with_key(secret).get("/audit/")

    assert response.status_code == 403
    assert response.json()["code"] == "key_not_allowed"


def test_another_organizations_admin_gets_the_404_of_an_unknown_slug(alice, globex):
    entry(alice)
    with globex:
        gina = User.objects.create_user("gina@example.com")
        membership_of(gina, globex, ADMIN)

    refused = client_for(gina, "acme").get("/audit/")
    unknown = client_for(gina, "no-such-organization").get("/audit/")

    assert (refused.status_code, refused.json()) == (404, unknown.json())
    assert client_for(gina, "globex").get("/audit/").json()["results"] == []


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_no_method_changes_an_entry(alice, method):
    assert getattr(as_(alice), method)("/audit/").status_code == 405


# --- filters ------------------------------------------------------------------------


@pytest.fixture
def several(alice, carol):
    return {
        "carol changed 7": entry(
            carol, action=Action.MONITOR_UPDATED, target_type="monitor", target_id=7
        ),
        "alice changed 7 for carol": entry(
            alice,
            action=Action.MONITOR_CONTACT_SET,
            target_type="monitor",
            target_id=7,
            subject_email="carol@example.com",
            at=AT + timedelta(hours=1),
        ),
        "alice changed 8": entry(
            alice,
            action=Action.MONITOR_UPDATED,
            target_type="monitor",
            target_id=8,
            at=AT + timedelta(hours=2),
        ),
        "pulse changed team 7": entry(None, target_id=7, at=AT + timedelta(hours=3)),
    }


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        (
            {"person": "carol@example.com"},
            ["alice changed 7 for carol", "carol changed 7"],
        ),
        (
            {"person": "Carol@Example.com"},
            ["alice changed 7 for carol", "carol changed 7"],
        ),
        ({"person": "nobody@example.com"}, []),
        ({"monitor": 7}, ["alice changed 7 for carol", "carol changed 7"]),
        ({"monitor": 99}, []),
        ({"action": "monitor.updated"}, ["alice changed 8", "carol changed 7"]),
        (
            {"from": "2026-12-01T11:00:00Z"},
            ["pulse changed team 7", "alice changed 8", "alice changed 7 for carol"],
        ),
        ({"to": "2026-12-01T11:00:00Z"}, ["carol changed 7"]),
        (
            {"from": "2026-12-01T13:00:00+02:00", "to": "2026-12-01T12:00:00Z"},
            ["alice changed 7 for carol"],
        ),
        ({"person": "carol@example.com", "action": "monitor.updated"}, ["carol changed 7"]),
        (
            {
                "person": "alice@example.com",
                "monitor": 8,
                "action": "monitor.updated",
                "from": "2026-12-01T12:00:00Z",
                "to": "2026-12-01T12:00:01Z",
            },
            ["alice changed 8"],
        ),
        ({"person": "carol@example.com", "monitor": 8}, []),
    ],
)  # fmt: skip
def test_filters_narrow_the_log_alone_and_together(alice, several, query, expected):
    assert ids(as_(alice), **query) == [several[name] for name in expected]


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ({"person": "alice@example.com"}, []),
        ({"monitor": 8}, []),
        ({"person": "carol@example.com"}, ["carol changed 7"]),
        ({"monitor": 7}, ["carol changed 7"]),
    ],
)
def test_a_filter_never_shows_a_member_more(carol, several, query, expected):
    assert ids(as_(carol), **query) == [several[name] for name in expected]


def test_what_someone_did_whose_account_is_gone_is_still_read_by_their_email(
    alice, bob
):
    pk = entry(bob)
    gone = User.objects.get(pk=bob.user_id)
    bob.delete()
    delete_with_events(gone)

    assert ids(as_(alice), person="bob@example.com") == [pk]


@pytest.mark.parametrize(
    ("query", "field"),
    [
        ({"action": "monitor.exploded"}, "action"),
        ({"person": "carol"}, "person"),
        ({"monitor": "payroll"}, "monitor"),
        ({"monitor": 0}, "monitor"),
        ({"monitor": 2**63}, "monitor"),
        ({"from": "yesterday"}, "from"),
        ({"from": "2026-12-01T10:00:00"}, "from"),
        ({"to": "2026-02-31T10:00:00Z"}, "to"),
        ({"from": "2026-12-02T00:00:00Z", "to": "2026-12-01T00:00:00Z"}, "to"),
        ({"before": "x"}, "before"),
    ],
)
def test_a_filter_that_means_nothing_is_a_400_naming_it(carol, query, field):
    response = as_(carol).get("/audit/", query)

    assert response.status_code == 400
    assert list(response.json()) == [field]


# --- pages --------------------------------------------------------------------------


def test_pages_neither_skip_nor_repeat_entries_of_one_moment(alice):
    made = [entry(alice, target_id=7, target_type="monitor") for _ in range(5)]
    entry(alice)
    client = as_(alice)
    seen, url = [], "/audit/?monitor=7&limit=2"

    while url:
        page = client.get(url.removeprefix("http://testserver/t/acme")).json()
        seen.append([row["id"] for row in page["results"]])
        url = page["next"]
        entry(alice, target_id=7, target_type="monitor")  # newer: on no later page

    newest_first = made[::-1]
    assert seen == [newest_first[:2], newest_first[2:4], newest_first[4:]]


def test_a_page_holds_a_hundred_entries_at_most(alice):
    for _ in range(101):
        entry(alice)

    page = as_(alice).get("/audit/", {"limit": 500}).json()

    assert len(page["results"]) == 100
    assert page["next"] is not None


@pytest.mark.parametrize("who", ["alice", "carol"])
def test_the_queries_do_not_grow_with_the_entries(who, request):
    reader = request.getfixturevalue(who)
    client = as_(reader)

    def queries(limit: int) -> int:
        with CaptureQueriesContext(connection) as captured:
            assert (
                len(client.get("/audit/", {"limit": limit}).json()["results"]) == limit
            )
        return len(captured)

    for _ in range(100):
        entry(reader)

    assert queries(1) == queries(100)


def test_pages_follow_the_time_where_ids_and_times_disagree(alice):
    """Two changes at once: the one that took its id first can take its time last."""
    first, second, third = (
        entry(alice, at=AT + timedelta(seconds=s)) for s in (3, 1, 2)
    )
    client = as_(alice)
    seen, url = [], "/audit/?limit=1"

    while url:
        page = client.get(url.removeprefix("http://testserver/t/acme")).json()
        seen += [row["id"] for row in page["results"]]
        url = page["next"]

    assert seen == [first, third, second]


def test_a_page_after_an_entry_the_filters_leave_out_starts_at_its_id(alice, carol):
    """A client that keeps `before` and changes the filters, or whose last entry was
    deleted meanwhile."""
    mine = entry(carol)
    others = entry(alice)
    entry(carol)

    page = as_(carol).get("/audit/", {"before": others}).json()

    assert [row["id"] for row in page["results"]] == [mine]


# A fifth of the entries: enough for Postgres to expect a match soon wherever it starts.
LONG_AGO = {"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T16:40:00Z"}


@pytest.mark.parametrize(
    "query",
    [
        {"person": "nobody@example.com"},
        {"action": "organization.deleted"},
        {"monitor": 99},
        {"monitor": 99, "action": "monitor.updated"},
        {"to": LONG_AGO["to"]},
        LONG_AGO,
        LONG_AGO | {"person": "person3@example.com"},
        LONG_AGO | {"action": "monitor.updated"},
        LONG_AGO | {"monitor": 103},
    ],
    ids=lambda query: "+".join(query),
)
@pytest.mark.parametrize("who", ["alice", "carol"])
def test_no_filter_reads_the_whole_log(who, query, request):
    """docs/adr/0044 has what each costs with a million entries."""
    reader = request.getfixturevalue(who)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    AuditEvent.objects.bulk_create(
        AuditEvent(
            actor_id=reader.user_id if n % 20 == 0 else n % 20,
            actor_email=f"person{n % 20}@example.com",
            actor_role="member",
            action=Action.MONITOR_UPDATED,
            target_type="monitor",
            target_id=100 + n % 20,
            changes={},
            at=start + timedelta(minutes=n),
        )
        for n in range(5000)
    )
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE audit_events")
    with CaptureQueriesContext(connection) as captured:
        as_(reader).get("/audit/", query)
    read = next(q["sql"] for q in captured if 'FROM "audit_events"' in q["sql"])

    with connection.cursor() as cursor:
        cursor.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {read}")
        (((plan,),),) = cursor.fetchall()

    # The window holds 1,000 of the 5,000; Carol's own are 250.
    assert rows_read(plan["Plan"]) <= 1000, plan


def rows_read(node: dict[str, Any]) -> int:
    below = sum(rows_read(child) for child in node.get("Plans", []))
    own = node["Actual Rows"] + node.get("Rows Removed by Filter", 0)
    return below or int(own * node["Actual Loops"])
