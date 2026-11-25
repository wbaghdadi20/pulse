"""Who sees which monitor, by role, through the API. In Acme, Alice is the owner, Bob
an admin, Carol and Dave members. Each has a monitor of their own, and `blog` is
assigned to nobody. An owner or an admin reaches every one; a member reaches theirs
and gets 404 for the rest, as for an id never used."""

import jwt
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework.test import APIClient

from accounts.models import User
from monitors import urls
from monitors.models import Check, Incident, Monitor
from orgs.models import Membership
from tests.conftest import (
    MONITOR_PAYLOAD,
    assignee_problems,
    client_for,
    create_monitor,
    membership_of,
    token_for,
)

pytestmark = pytest.mark.django_db

ROLES = {
    "alice": Membership.Role.OWNER,
    "bob": Membership.Role.ADMIN,
    "carol": Membership.Role.MEMBER,
    "dave": Membership.Role.MEMBER,
}
OWN = {"alice": "site", "bob": "api", "carol": "shop", "dave": "docs"}

# Every way to reach one monitor by its id: (method, route name, body, success).
BY_ID = [
    ("get", "monitor-detail", None, 200),
    ("patch", "monitor-detail", {"interval_s": 60}, 200),
    ("delete", "monitor-detail", None, 204),
    ("post", "monitor-check", None, 200),
    ("get", "monitor-uptime", None, 200),
    ("post", "monitor-incidents", {"cause": "planned"}, 201),
]
# Whose monitor the caller asks for: their own, another member's (Dave's), nobody's.
KINDS = ["own", "another member's", "unassigned"]
CALLERS = ["alice", "bob", "carol"]
SEES_EVERY_MONITOR = {"alice", "bob"}


@pytest.fixture
def acme_people(acme) -> dict[str, Membership]:
    people = {}
    for name, role in ROLES.items():
        user = User.objects.create_user(f"{name}@example.com")
        people[name] = membership_of(user, role=role)
    for name, monitor in OWN.items():
        create_monitor(people[name], name=monitor)
    create_monitor(None, name="blog")
    return people


def client_of(membership: Membership) -> APIClient:
    assert membership.user is not None
    return client_for(membership.user)


def target(caller: str, kind: str) -> Monitor:
    name = {"own": OWN[caller], "another member's": "docs", "unassigned": "blog"}
    return Monitor.objects.get(name=name[kind])


def call(client: APIClient, method: str, route: str, body, pk: int):
    return getattr(client, method)(reverse(route, args=[pk]), body, format="json")


def state(monitor_pk: int) -> tuple[int | None, int, int]:
    """What any of the calls would change about the monitor."""
    monitor = Monitor.objects.filter(pk=monitor_pk).first()
    return (
        monitor.interval_s if monitor else None,
        Check.objects.filter(monitor_id=monitor_pk).count(),
        Incident.objects.filter(monitor_id=monitor_pk).count(),
    )


@pytest.mark.parametrize("method, route, body, success", BY_ID)
@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("caller", CALLERS)
def test_each_route_by_role(
    acme_people, fake_check, caller, kind, method, route, body, success
):
    monitor = target(caller, kind)
    before = state(monitor.pk)

    response = call(client_of(acme_people[caller]), method, route, body, monitor.pk)

    if caller in SEES_EVERY_MONITOR or kind == "own":
        assert response.status_code == success, response.content
        assert state(monitor.pk) != before or method == "get"
        if method != "delete":  # acting on it never reassigns it
            assert Monitor.objects.get(pk=monitor.pk).assignee_id == monitor.assignee_id
    else:
        assert response.status_code == 404
        assert response.json() == {"detail": f"Monitor {monitor.pk} not found."}
        assert state(monitor.pk) == before


def test_every_route_that_takes_a_monitor_id_is_in_the_list_above():
    """A new /monitors/<pk>/... route fails here until it is added to BY_ID."""
    taking_an_id = {
        entry.name for entry in urls.urlpatterns if "pk" in entry.pattern.converters
    }

    assert taking_an_id == {route for _, route, _, _ in BY_ID}


@pytest.mark.parametrize("query", ["", "?after=0"], ids=["offset", "keyset"])
@pytest.mark.parametrize("caller", CALLERS)
def test_the_list_by_role(acme_people, caller, query):
    answer = client_of(acme_people[caller]).get(f"/monitors/{query}").json()

    names = [row["name"] for row in answer["results"]]
    if caller in SEES_EVERY_MONITOR:
        assert names == ["site", "api", "shop", "docs", "blog"]
    else:
        assert names == [OWN[caller]]
    assert answer.get("count", len(names)) == len(names)


def test_a_member_cannot_tell_an_unassigned_monitor_from_an_id_never_used(
    acme_people,
):
    carol = client_of(acme_people["carol"])
    blog = Monitor.objects.get(name="blog")
    never_used = max(Monitor.objects.values_list("pk", flat=True)) + 1000

    hidden = carol.get(f"/monitors/{blog.pk}/")
    missing = carol.get(f"/monitors/{never_used}/")

    assert (hidden.status_code, missing.status_code) == (404, 404)
    assert hidden.json()["detail"].replace(str(blog.pk), "N") == missing.json()[
        "detail"
    ].replace(str(never_used), "N")


def test_every_answer_says_who_the_monitor_is_assigned_to(acme_people):
    alice, carol = acme_people["alice"], acme_people["carol"]
    rows = client_of(alice).get("/monitors/").json()["results"]

    assert {row["name"]: row["assignee"] for row in rows} == {
        name: {"id": acme_people[person].pk, "email": f"{person}@example.com"}
        for person, name in OWN.items()
    } | {"blog": None}

    shop = Monitor.objects.get(name="shop")
    expected = {"id": carol.pk, "email": "carol@example.com"}
    assert client_of(alice).get(f"/monitors/{shop.pk}/").json()["assignee"] == expected
    changed = client_of(carol).patch(f"/monitors/{shop.pk}/", {"interval_s": 60})
    assert changed.json()["assignee"] == expected


def test_a_new_monitor_is_assigned_to_its_creator_whatever_the_role(acme_people):
    for name in ("alice", "bob", "carol"):
        body = {**MONITOR_PAYLOAD, "name": f"{name}-new"}

        created = client_of(acme_people[name]).post("/monitors/", body, format="json")

        assert created.status_code == 201
        assert created.json()["assignee"] == {
            "id": acme_people[name].pk,
            "email": f"{name}@example.com",
        }


def test_an_assignee_whose_account_is_gone_shows_with_no_email(acme_people):
    dave = acme_people["dave"]
    assert dave.user is not None
    dave.user.delete()  # from the shell: the membership stays, SET_NULL

    rows = client_of(acme_people["bob"]).get("/monitors/").json()["results"]

    assert {row["name"]: row["assignee"] for row in rows}["docs"] == {
        "id": dave.pk,
        "email": None,
    }


def test_an_assignee_of_another_organization_never_shows_its_email(acme_people, globex):
    """Only a stored foreign id could do this, which the services refuse
    (assignee_problems); the answer still names nobody of globex."""
    gina = membership_of(User.objects.create_user("gina@example.com"), globex)
    Monitor.objects.filter(name="docs").update(assignee=gina)

    rows = client_of(acme_people["alice"]).get("/monitors/").json()["results"]

    assert {row["name"]: row["assignee"] for row in rows}["docs"] == {
        "id": gina.pk,
        "email": None,
    }
    assert assignee_problems() == [
        f"acme: monitor {rows[3]['id']} -> membership {gina.pk}"
    ]


def test_the_list_costs_the_same_queries_for_1_and_for_20_monitors(acme_people):
    alice = client_of(acme_people["alice"])
    Monitor.objects.all().delete()
    create_monitor(acme_people["carol"], name="only")

    def queries() -> int:
        with CaptureQueriesContext(connection) as captured:
            assert alice.get("/monitors/").status_code == 200
        return len(captured)

    one = queries()
    for n in range(19):
        member = membership_of(User.objects.create_user(f"m{n}@example.com"))
        create_monitor(member, name=f"m{n}")
    assert Monitor.objects.count() == 20

    assert queries() == one == 4  # SET search_path, the caller, COUNT, the page


def test_a_change_of_role_applies_from_the_next_request(acme_people):
    """The role is read from the database with the membership on every request,
    never from the token, which does not carry it."""
    carol_m, bob_m = acme_people["carol"], acme_people["bob"]
    carol, bob = client_of(carol_m), client_of(bob_m)
    blog = Monitor.objects.get(name="blog")
    assert carol.get(f"/monitors/{blog.pk}/").status_code == 404

    Membership.objects.filter(pk=carol_m.pk).update(role=Membership.Role.ADMIN)
    Membership.objects.filter(pk=bob_m.pk).update(role=Membership.Role.MEMBER)

    assert carol.get(f"/monitors/{blog.pk}/").status_code == 200
    assert bob.get(f"/monitors/{blog.pk}/").status_code == 404
    assert bob_m.user is not None
    claims = jwt.decode(token_for(bob_m.user), options={"verify_signature": False})
    assert not {"role", "membership", "organization"} & set(claims)
