"""Tags through the API (docs/adr/0070): the organization's labels at /t/<slug>/tags/,
and putting them on monitors. The route lists (tests/orgs/test_every_route.py,
test_route_actions.py) hold every route against every caller; two people at once:
test_tag_races.py; what a route does with a tag: test_routes_api.py."""

from typing import Any

import pytest
from django.db import DataError, IntegrityError, transaction

from accounts.models import User
from audit.models import AuditEvent
from core.db import violated_constraint
from monitors.models import AlertRoute, Monitor, MonitorTag, RouteTag, Tag
from orgs import limits
from orgs.limits import Limits
from orgs.models import Membership
from teams.models import TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    TenantClient,
    client_for,
    client_with_key,
    create_api_key,
    create_destination,
    create_monitor,
    create_route,
    create_team,
    membership_of,
)
from tests.notifications.test_destinations import demoted_when_the_lock_is_taken

pytestmark = pytest.mark.django_db

ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}
BAD_NAME = {
    "name": [
        "Lowercase letters a to z, digits, - and _ only, starting with a letter or "
        "a digit."
    ]
}


def person(email: str, role: Membership.Role = Membership.Role.ADMIN) -> Membership:
    return membership_of(User.objects.create_user(email), role=role)


def client_of(membership: Membership) -> TenantClient:
    assert membership.user is not None
    client = client_for(membership.user)
    assert isinstance(client, TenantClient)
    return client


@pytest.fixture
def admin(acme) -> TenantClient:
    return client_of(person("admin@example.com"))


@pytest.fixture
def member(acme) -> TenantClient:
    return client_of(person("member@example.com", Membership.Role.MEMBER))


@pytest.fixture
def payments(acme) -> Tag:
    return Tag.objects.create(name="payments")


def create(client: Any, name: Any) -> Any:
    return client.post("/tags/", {"name": name}, format="json")


def rename(client: Any, tag: Tag, name: Any) -> Any:
    return client.patch(f"/tags/{tag.pk}/", {"name": name}, format="json")


def limited(monkeypatch, **values: int) -> None:
    monkeypatch.setattr(limits, "limits_of", lambda org: Limits(**values))


def reached(limit: str, value: int) -> dict[str, Any]:
    return {
        "detail": f"This organization has reached its limit of {value} for {limit}.",
        "code": "limit_reached",
        "limit": limit,
        "value": value,
    }


def entries(target_type: str) -> list[AuditEvent]:
    return list(AuditEvent.objects.filter(target_type=target_type).order_by("id"))


# --- the organization's tags -------------------------------------------------------------


def test_an_admin_makes_a_tag_that_every_member_and_key_reads(admin, member):
    response = create(admin, "payments")

    tag = Tag.objects.get()
    assert response.status_code == 201
    assert response.json() == {
        "id": tag.pk,
        "name": "payments",
        "created_at": tag.created_at.isoformat().replace("+00:00", "Z"),
    }
    _, secret = create_api_key("member", team=create_team("ERP"))
    for reader in (admin, member, client_with_key(secret)):
        assert reader.get("/tags/").json() == {
            "next": None,
            "results": [response.json()],
        }


def test_the_list_pages_after_the_last_id(admin):
    tags = [Tag.objects.create(name=name).pk for name in ("c", "b", "a")]

    first = admin.get("/tags/?limit=2").json()
    second = admin.get(f"/tags/?limit=2&after={tags[1]}").json()

    assert [row["id"] for row in first["results"]] == tags[:2]
    assert f"after={tags[1]}&" in first["next"]
    assert [row["id"] for row in second["results"]] == tags[2:]
    assert second["next"] is None
    assert admin.get("/tags/?after=-1").status_code == 400


def test_a_renamed_tag_is_the_same_tag(admin, payments):
    response = rename(admin, payments, "pay")

    assert response.status_code == 200
    assert (response.json()["id"], response.json()["name"]) == (payments.pk, "pay")


def test_a_deleted_tag_is_gone_and_its_name_is_free(admin, payments):
    assert admin.delete(f"/tags/{payments.pk}/").status_code == 204

    assert admin.get("/tags/").json()["results"] == []
    assert create(admin, "payments").status_code == 201


@pytest.mark.parametrize("name", ["a", "7", "erp-2_b", "x" * 50, "a-", "  payments\n"])
def test_a_name_that_is_one_is_kept_without_the_spaces_around_it(admin, name):
    assert create(admin, name).json()["name"] == name.strip()


# The last ones look like Latin letters: a full-width a, a Cyrillic а, a dotless i, and
# an e with its accent as a character of its own.
NOT_NAMES = [
    "Payments",
    "PAY",
    "-pay",
    "_pay",
    "pay roll",
    "pay\nroll",
    "pay.roll",
    "é",
    "ａ",
    "\u0430",
    "\u0131",
    "e\u0301",
]


@pytest.mark.parametrize("name", NOT_NAMES)
def test_a_name_that_is_none_is_a_400_and_refused_by_the_database_too(
    admin, payments, name
):
    made, renamed = create(admin, name), rename(admin, payments, name)

    assert (made.status_code, made.json()) == (400, BAD_NAME)
    assert (renamed.status_code, renamed.json()) == (400, BAD_NAME)
    with pytest.raises(IntegrityError) as refused, transaction.atomic():
        Tag.objects.create(name=name)
    assert violated_constraint(refused.value) == "ck_tag_name"


def test_a_name_of_51_characters_is_a_400_and_refused_by_the_database_too(admin):
    response = create(admin, "x" * 51)

    assert (response.status_code, response.json()) == (
        400,
        {"name": ["Ensure this field has no more than 50 characters."]},
    )
    with pytest.raises(DataError), transaction.atomic():
        Tag.objects.create(name="x" * 51)


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({}, "This field is required."),
        ({"name": ""}, "This field may not be blank."),
        ({"name": "  "}, "This field may not be blank."),
        ({"name": None}, "This field may not be null."),
        ({"name": ["pay"]}, BAD_NAME["name"][0]),
        ({"name": "a\x00"}, "Null characters are not allowed."),
    ],
)
def test_a_name_that_is_missing_or_no_text_is_a_400_on_it(admin, payments, body, error):
    made = admin.post("/tags/", body, format="json")
    renamed = admin.patch(f"/tags/{payments.pk}/", body, format="json")

    assert (made.status_code, renamed.status_code) == (400, 400)
    assert error in made.json()["name"]
    assert error in renamed.json()["name"]


def test_a_name_taken_is_a_409_on_making_and_on_renaming(admin, payments):
    staging = Tag.objects.create(name="staging")
    taken = {"detail": 'A tag named "payments" exists.', "code": "name_taken"}

    made, renamed = create(admin, "payments"), rename(admin, staging, "payments")

    assert (made.status_code, made.json()) == (409, taken)
    assert (renamed.status_code, renamed.json()) == (409, taken)
    staging.refresh_from_db()
    assert staging.name == "staging"


def test_the_tag_after_the_last_one_allowed_is_a_409(admin, payments, monkeypatch):
    limited(monkeypatch, max_tags=2)

    assert create(admin, "staging").status_code == 201
    over = create(admin, "production")

    assert (over.status_code, over.json()) == (409, reached("max_tags", 2))
    assert rename(admin, payments, "pay").status_code == 200
    assert admin.delete(f"/tags/{payments.pk}/").status_code == 204
    assert create(admin, "production").status_code == 201


def test_an_organization_has_at_most_100_tags_by_default(admin):
    Tag.objects.bulk_create(Tag(name=f"t{n}") for n in range(99))

    assert create(admin, "the-100th").status_code == 201
    assert create(admin, "one-more").json() == reached("max_tags", 100)


def test_each_organization_has_its_own_tags(admin, payments, globex):
    with globex:
        Tag.objects.create(pk=777_777, name="theirs")

    assert [row["id"] for row in admin.get("/tags/").json()["results"]] == [payments.pk]
    assert create(admin, "theirs").status_code == 201
    unknown = {"detail": "Tag 777777 not found."}
    for method in ("patch", "delete"):
        answer = getattr(admin, method)("/tags/777777/", {"name": "x"}, format="json")
        assert (answer.status_code, answer.json()) == (404, unknown)
    with globex:
        assert Tag.objects.get(pk=777_777).name == "theirs"


# --- who, and in which order it answers -----------------------------------------------------


@pytest.mark.parametrize("who", ["member in no team", "lead", "member's key"])
def test_only_the_owner_and_admins_make_rename_and_delete_tags(acme, payments, who):
    if who == "member's key":
        client: Any = client_with_key(create_api_key("member")[1])
    else:
        membership = person("member@example.com", Membership.Role.MEMBER)
        if who == "lead":
            create_team("ERP", {membership: TeamRole.LEAD})
        client = client_of(membership)

    for response in (
        create(client, "mine"),
        rename(client, payments, "mine"),
        client.delete(f"/tags/{payments.pk}/"),
    ):
        assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
    assert list(Tag.objects.values_list("name", flat=True)) == ["payments"]


def test_an_admins_key_manages_tags(acme):
    client = client_with_key(create_api_key("admin")[1])

    made = create(client, "payments")

    assert made.status_code == 201
    place = f"/tags/{made.json()['id']}/"
    assert client.patch(place, {"name": "pay"}, format="json").status_code == 200
    assert client.delete(place).status_code == 204


def test_the_tag_comes_before_the_body_and_the_body_before_the_role(member, payments):
    assert member.patch("/tags/999999/", {"name": "A"}, format="json").json() == {
        "detail": "Tag 999999 not found."
    }
    assert member.delete("/tags/999999/").status_code == 404
    assert rename(member, payments, "A").json() == BAD_NAME
    assert create(member, "A").json() == BAD_NAME


@pytest.mark.parametrize("method", ["post", "patch", "delete"])
def test_an_admin_demoted_while_the_change_waits_changes_nothing(
    acme, payments, monkeypatch, method
):
    demoted = person("demoted@example.com")
    client = client_of(demoted)
    path = "/tags/" if method == "post" else f"/tags/{payments.pk}/"
    demoted_when_the_lock_is_taken(monkeypatch, demoted)

    response = getattr(client, method)(path, {"name": "new"}, format="json")

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
    assert list(Tag.objects.values_list("name", flat=True)) == ["payments"]
    assert entries("tag") == []


# --- a tag that a route filters on ----------------------------------------------------------


def routed_on(*tags: Tag, **fields: Any) -> AlertRoute:
    destination = create_destination(f"d{AlertRoute.objects.count()}", routed=False)
    route = create_route(destination, **fields)
    RouteTag.objects.bulk_create(RouteTag(route=route, tag=tag) for tag in tags)
    return route


def test_a_tag_a_route_uses_is_not_deleted_until_none_does(admin, payments):
    """Without its filter the route would send every monitor's alerts."""
    staging = Tag.objects.create(name="staging")
    enabled, disabled = routed_on(payments, staging), routed_on(payments, enabled=False)
    MonitorTag.objects.create(monitor=create_monitor(), tag=payments)

    response = admin.delete(f"/tags/{payments.pk}/")

    assert response.status_code == 409
    assert response.json() == {
        "detail": "Alert routes filter on this tag. Take it off them first.",
        "code": "tag_in_use",
        "routes": [enabled.pk, disabled.pk],
    }
    assert RouteTag.objects.count() == 3
    assert MonitorTag.objects.count() == 1
    assert entries("tag") == []

    RouteTag.objects.filter(tag=payments).delete()
    assert admin.delete(f"/tags/{payments.pk}/").status_code == 204


# --- tags on monitors ------------------------------------------------------------------------


def place(monitor: Monitor, tag: Tag) -> str:
    return f"/monitors/{monitor.pk}/tags/{tag.pk}/"


def tags_of(client: Any, monitor: Monitor) -> list[str]:
    shown = client.get(f"/monitors/{monitor.pk}/").json()["tags"]
    return [tag["name"] for tag in shown]


def tagged(monitor: Monitor, *names: str) -> list[Tag]:
    tags = [Tag.objects.create(name=name) for name in names]
    MonitorTag.objects.bulk_create(MonitorTag(monitor=monitor, tag=tag) for tag in tags)
    return tags


def test_a_tag_put_on_a_monitor_is_on_it_until_taken_off(admin, monitor, payments):
    for _ in range(2):
        response = admin.put(place(monitor, payments))
        assert (response.status_code, response.content) == (204, b"")
        assert tags_of(admin, monitor) == ["payments"]

    for _ in range(2):
        response = admin.delete(place(monitor, payments))
        assert (response.status_code, response.content) == (204, b"")
        assert tags_of(admin, monitor) == []


def test_every_answer_with_a_monitor_has_its_tags_by_name(admin, member, monitor):
    b, a = tagged(monitor, "b", "a")
    shown = [{"id": a.pk, "name": "a"}, {"id": b.pk, "name": "b"}]
    path = f"/monitors/{monitor.pk}/"

    assert member.get(path).json()["tags"] == shown
    (listed,) = member.get("/monitors/").json()["results"]
    assert listed["tags"] == shown
    assert admin.patch(path, {"interval_s": 60}, format="json").json()["tags"] == shown
    assert admin.delete(path).status_code == 204
    (deleted,) = admin.get("/monitors/deleted/").json()["results"]
    assert deleted["tags"] == shown
    assert admin.post(f"{path}restore/").json()["tags"] == shown


@pytest.mark.parametrize("target", [None, "99.9"])
def test_a_new_monitor_has_none_whatever_its_body_says(admin, payments, target):
    body = {
        **MONITOR_PAYLOAD,
        "availability_target": target,
        "tags": [{"id": payments.pk, "name": "payments"}],
    }

    response = admin.post("/monitors/", body, format="json")

    assert (response.status_code, response.json()["tags"]) == (201, [])
    assert not MonitorTag.objects.exists()


def test_a_renamed_tag_shows_its_new_name_and_a_deleted_one_leaves(admin, monitor):
    pay, _ = tagged(monitor, "payments", "web")

    rename(admin, pay, "pay")
    assert tags_of(admin, monitor) == ["pay", "web"]
    admin.delete(f"/tags/{pay.pk}/")
    assert tags_of(admin, monitor) == ["web"]


def test_a_full_page_of_monitors_takes_no_query_more_for_their_tags(
    admin, django_assert_num_queries
):
    """As a page of monitors without tags (tests/monitors/test_latest_check.py)."""
    tags = Tag.objects.bulk_create(Tag(name=f"t{n:02}") for n in range(20))
    monitors = [create_monitor(name=f"m{n}") for n in range(100)]
    MonitorTag.objects.bulk_create(
        MonitorTag(monitor=monitor, tag=tag) for monitor in monitors for tag in tags
    )

    with django_assert_num_queries(6):
        rows = admin.get("/monitors/?limit=100").json()["results"]

    assert len(rows) == 100
    assert all(
        [t["name"] for t in row["tags"]] == [t.name for t in tags] for row in rows
    )


def test_the_21st_tag_is_a_409_and_one_already_there_never_is(admin, monitor, payments):
    tags = tagged(monitor, *(f"t{n}" for n in range(20)))

    over = admin.put(place(monitor, payments))

    assert (over.status_code, over.json()) == (409, reached("tags_per_monitor", 20))
    assert admin.put(place(monitor, tags[0])).status_code == 204
    assert admin.delete(place(monitor, tags[0])).status_code == 204
    assert admin.put(place(monitor, payments)).status_code == 204


def attempt(client: Any, monitor: Monitor, tag: Tag) -> set[int]:
    """What putting it on and taking it off answer."""
    answers = client.put(place(monitor, tag)), client.delete(place(monitor, tag))
    return {answer.status_code for answer in answers}


def test_the_lead_of_its_team_and_admins_tag_a_monitor(admin, payments):
    lead, member = (
        person(f"{name}@example.com", Membership.Role.MEMBER)
        for name in ("lead", "member")
    )
    erp = create_team("ERP", {lead: TeamRole.LEAD, member: TeamRole.MEMBER})
    ours = create_monitor(member, name="ours", team=erp)
    theirs = create_monitor(lead, name="theirs", team=create_team("Payroll"))
    nobodys = create_monitor(lead, name="nobody's")

    answers = {
        (who, monitor.name): attempt(client, monitor, payments)
        for who, client in (
            ("admin", admin),
            ("lead", client_of(lead)),
            ("member", client_of(member)),
            ("lead's key", client_with_key(create_api_key("lead", team=erp)[1])),
            ("member's key", client_with_key(create_api_key("member", team=erp)[1])),
        )
        for monitor in (ours, theirs, nobodys)
    }

    allowed = {who for who, codes in answers.items() if codes == {204}}
    assert allowed == {
        ("admin", "ours"),
        ("admin", "theirs"),
        ("admin", "nobody's"),
        ("lead", "ours"),
        ("lead's key", "ours"),
    }
    assert all(codes == {403} for who, codes in answers.items() if who not in allowed)


def test_the_contact_gets_no_right_to_tag_it(monitor, payments):
    carol = person("carol@example.com", Membership.Role.MEMBER)
    Monitor.objects.filter(pk=monitor.pk).update(contact=carol)

    response = client_of(carol).put(place(monitor, payments))

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)
    assert not MonitorTag.objects.exists()


@pytest.mark.parametrize("method", ["put", "delete"])
def test_the_monitor_comes_first_then_the_tag_then_the_role(
    member, monitor, payments, globex, method
):
    with globex:
        Tag.objects.create(pk=777_777, name="theirs")
    call = getattr(member, method)

    for path, detail in (
        ("/monitors/999999/tags/999999/", "Monitor 999999 not found."),
        (f"/monitors/{monitor.pk}/tags/999999/", "Tag 999999 not found."),
        (f"/monitors/{monitor.pk}/tags/777777/", "Tag 777777 not found."),
    ):
        response = call(path)
        assert (response.status_code, response.json()) == (404, {"detail": detail})
    assert call(place(monitor, payments)).status_code == 403


def test_a_deleted_monitor_is_not_tagged(admin, monitor, payments):
    admin.delete(f"/monitors/{monitor.pk}/")

    assert attempt(admin, monitor, payments) == {404}


def test_the_public_page_does_not_show_tags(admin, api):
    tagged(create_monitor(name="website", is_public=True), "secret-project")

    assert "secret-project" not in api.get("/status").content.decode()


# --- the audit log ------------------------------------------------------------------------


def test_each_change_of_a_tag_writes_one_entry(admin):
    tag = Tag.objects.get(pk=create(admin, "payments").json()["id"])
    rename(admin, tag, "pay")
    rename(admin, tag, "pay")
    for name in ("web", "api"):
        MonitorTag.objects.create(monitor=create_monitor(name=name), tag=tag)
    admin.delete(f"/tags/{tag.pk}/")

    recorded = entries("tag")
    assert [(e.action, e.changes) for e in recorded] == [
        ("tag.created", {"name": {"after": "payments"}}),
        ("tag.updated", {"name": {"before": "payments", "after": "pay"}}),
        ("tag.deleted", {"name": {"before": "pay"}, "monitors": {"before": 2}}),
    ]
    assert {(e.target_id, e.actor_email) for e in recorded} == {
        (tag.pk, "admin@example.com")
    }


def test_a_refused_change_writes_no_entry(admin, member, payments):
    create(admin, "payments")
    create(admin, "A")
    create(member, "mine")
    rename(admin, payments, "A")

    assert entries("tag") == []


def test_a_monitor_records_its_tags_before_and_after(admin, monitor, payments):
    tagged(monitor, "web")

    for method in ("put", "put", "delete", "delete"):
        getattr(admin, method)(place(monitor, payments))

    assert [(e.action, e.target_id, e.changes) for e in entries("monitor")] == [
        (
            "monitor.updated",
            monitor.pk,
            {"tags": {"before": ["web"], "after": ["payments", "web"]}},
        ),
        (
            "monitor.updated",
            monitor.pk,
            {"tags": {"before": ["payments", "web"], "after": ["web"]}},
        ),
    ]
