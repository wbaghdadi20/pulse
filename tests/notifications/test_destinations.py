"""An organization's destinations through the API: /t/<slug>/destinations/, its
detail, deleted/ and restore/. The route lists (tests/orgs/test_every_route.py,
test_route_actions.py) hold every route against every caller; this file holds what
each answer says."""

import hashlib
import logging
from datetime import datetime, timedelta
from typing import Any

import pytest
from cryptography.fernet import Fernet
from django.db import connection
from django.db.models.functions import Now
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from accounts.models import User
from audit.models import AuditEvent
from core import encryption
from notifications.models import Destination
from notifications.secrets import SECRET_PREFIX, credentials_of
from orgs import members
from orgs.models import Membership, Organization
from teams.models import TeamRole
from tests.conftest import (
    SAME_SHORT_SHA256,
    TenantClient,
    client_with_key,
    create_api_key,
    create_destination,
    create_team,
    membership_of,
    token_for,
)

pytestmark = pytest.mark.django_db

WEBHOOK_URL = "https://hooks.example.com/T0/abc123secret?token=xyz"
SLACK_URL = "https://hooks.slack.com/services/T0123/B0456/abcSlackToken"
ROLE_NOT_ALLOWED = {
    "detail": "Your role does not allow this.",
    "code": "role_not_allowed",
}
KEY_NOT_ALLOWED = {"detail": "An API key cannot do this.", "code": "key_not_allowed"}
REAUTH_REQUIRED = {"detail": "Confirm your password.", "code": "reauth_required"}


def person(email: str, role: Membership.Role = Membership.Role.ADMIN) -> Membership:
    return membership_of(User.objects.create_user(email), role=role)


def client_of(membership: Membership, minutes_since_login: int = 0) -> TenantClient:
    """0 minutes: a recent password; more than 5: none."""
    assert membership.user is not None
    login = timezone.now() - timedelta(minutes=minutes_since_login)
    client = TenantClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {token_for(membership.user, now=login)}"
    )
    return client


@pytest.fixture
def admin(acme) -> TenantClient:
    return client_of(person("admin@example.com"))


@pytest.fixture
def stale_admin(acme) -> TenantClient:
    return client_of(person("stale-admin@example.com"), minutes_since_login=10)


def create(client: TenantClient, **body: Any):
    return client.post(
        "/destinations/", {"name": "On-call", "type": "webhook", **body}, format="json"
    )


def digests_in(texts: list[str], *urls: str) -> list[str]:
    """The URLs whose SHA-256, or the first 8 characters of it, is in a text."""
    return [
        url
        for url in urls
        if any(hashlib.sha256(url.encode()).hexdigest()[:8] in text for text in texts)
    ]


def entries() -> list[AuditEvent]:
    return list(AuditEvent.objects.filter(target_type="destination").order_by("id"))


# --- C-T1: owners and admins ---------------------------------------------------------


@pytest.mark.parametrize("who", ["owner", "admin"])
def test_the_owner_and_admins_create_each_type(api, admin, mail_on, who):
    client = api if who == "owner" else admin

    hook = create(client, name="Hook", url=WEBHOOK_URL)
    slack = create(client, name="Slack", type="slack", url=SLACK_URL)
    mail = create(client, name="Mail", type="email", to="oncall@acme.test")

    assert [r.status_code for r in (hook, slack, mail)] == [201, 201, 201]
    assert hook.json()["secret"].startswith(SECRET_PREFIX)
    assert slack.json()["secret"] is None
    assert mail.json() == {
        "id": mail.json()["id"],
        "layer": "organization",
        "name": "Mail",
        "type": "email",
        "url": None,
        "to": "oncall@acme.test",
        "status": "active",
        "status_reason": "",
        "secret_created_at": None,
        "created_at": mail.json()["created_at"],
        "routed": False,  # the hook was the first
        "last_ping": None,
        "health": {
            "state": "untested",
            "since": None,
            "observed_at": None,
            "reason": None,
        },
        "secret": None,
    }


def test_the_list_and_the_detail_show_what_may_be_shown(admin):
    made = create(admin, url=WEBHOOK_URL).json()

    listed = admin.get("/destinations/")
    detail = admin.get(f"/destinations/{made['id']}/")

    assert listed.status_code == detail.status_code == 200
    shown = {key: value for key, value in made.items() if key != "secret"}
    assert listed.json() == {"next": None, "results": [shown]}
    assert detail.json() == shown
    assert shown["url"] == "https://hooks.example.com/…"
    assert "url_fingerprint" not in shown


def test_an_empty_list_and_a_bad_cursor(admin):
    assert admin.get("/destinations/").json() == {"next": None, "results": []}
    assert admin.get("/destinations/?after=text").status_code == 400
    assert admin.get("/destinations/?after=-1").status_code == 400


def test_name_and_status_change_and_status_reason_stays_blank(admin):
    made = create(admin, url=WEBHOOK_URL).json()
    place = f"/destinations/{made['id']}/"

    renamed = admin.patch(place, {"name": "Pager"}, format="json")
    off = admin.patch(place, {"status": "inactive"}, format="json")
    on = admin.patch(place, {"status": "active"}, format="json")

    assert renamed.json()["name"] == "Pager"
    assert off.json()["status"] == "inactive"
    assert on.json()["status"] == "active"
    assert on.json()["status_reason"] == ""
    assert [e.action for e in entries()] == [
        "destination.created",
        "destination.updated",
        "destination.updated",
        "destination.updated",
    ]


@pytest.mark.parametrize(
    ("name", "status"),
    [("x" * 100, 201), ("x" * 101, 400), ("   ", 400)],
    ids=["100 characters", "101", "blank"],
)
def test_the_name_length(admin, name, status):
    assert create(admin, name=name, url=WEBHOOK_URL).status_code == status


def test_the_list_takes_as_many_queries_for_thirty_rows_as_for_one(admin):
    create_destination("first")
    with CaptureQueriesContext(connection) as one:
        assert admin.get("/destinations/?limit=30").status_code == 200
    for number in range(29):
        create_destination(f"more-{number}")
    with CaptureQueriesContext(connection) as thirty:
        page = admin.get("/destinations/?limit=30").json()

    assert len(page["results"]) == 30
    assert len(thirty) == len(one)


def test_the_list_pages_after_the_last_id(admin):
    rows = [create_destination(f"d{n}") for n in range(3)]

    first = admin.get("/destinations/?limit=2").json()

    assert [r["id"] for r in first["results"]] == [rows[0].pk, rows[1].pk]
    second = admin.get(first["next"]).json()
    assert [r["id"] for r in second["results"]] == [rows[2].pk]
    assert second["next"] is None


# --- C-T2: who may not ---------------------------------------------------------------


@pytest.fixture
def member_in_no_team(acme) -> TenantClient:
    return client_of(person("member@example.com", Membership.Role.MEMBER))


@pytest.fixture
def lead(acme) -> TenantClient:
    lead = person("lead@example.com", Membership.Role.MEMBER)
    create_team("ERP", {lead: TeamRole.LEAD})
    return client_of(lead)


ROUTES = [
    ("get", "/destinations/", None),
    ("post", "/destinations/", {"name": "x", "type": "webhook", "url": "nope"}),
    ("get", "/destinations/deleted/", None),
    ("get", "/destinations/999999/", None),
    ("patch", "/destinations/999999/", {"url": "nope"}),
    ("delete", "/destinations/999999/", None),
    ("post", "/destinations/999999/restore/", None),
]


@pytest.mark.parametrize("who", ["member_in_no_team", "lead"])
@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_a_member_hears_about_the_role_before_an_unknown_id_or_a_bad_body(
    request, who, method, path, body
):
    client = request.getfixturevalue(who)

    response = getattr(client, method)(path, body, format="json")

    assert (response.status_code, response.json()) == (403, ROLE_NOT_ALLOWED)


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
def test_an_admin_api_key_is_refused_every_route(acme, method, path, body):
    _, secret = create_api_key("admin")

    response = getattr(client_with_key(secret), method)(path, body, format="json")

    assert (response.status_code, response.json()) == (403, KEY_NOT_ALLOWED)


def test_each_organization_lists_only_its_own(admin, globex):
    create_destination("acme-hook")
    theirs = User.objects.create_user("globex-admin@example.com")
    membership_of(theirs, globex, role=Membership.Role.ADMIN)
    with globex:
        create_destination("globex-hook")
    globex_admin = TenantClient("globex")
    globex_admin.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(theirs)}")

    ours = [r["name"] for r in admin.get("/destinations/").json()["results"]]
    their = [r["name"] for r in globex_admin.get("/destinations/").json()["results"]]

    assert (ours, their) == (["acme-hook"], ["globex-hook"])


def test_rows_of_another_layer_are_never_listed_or_found(admin):
    other = create_destination("personal")
    Destination.objects.filter(pk=other.pk).update(scope="resource")

    assert admin.get("/destinations/").json()["results"] == []
    assert admin.get(f"/destinations/{other.pk}/").status_code == 404


# --- C-T3: a URL and a secret are never shown again ----------------------------------


def logged(caplog) -> list[str]:
    """Each record's message and every field it carries, as a JSON log line would."""
    return [f"{record.getMessage()} {vars(record)}" for record in caplog.records]


def secrets_in(texts: list[str], *values: str) -> list[str]:
    return [value for value in values if any(value in text for text in texts)]


def test_a_webhook_secret_is_answered_once_and_the_url_never_again(
    admin, caplog, django_capture_on_commit_callbacks
):
    caplog.set_level(logging.DEBUG)

    with django_capture_on_commit_callbacks(execute=True):
        made = create(admin, url=WEBHOOK_URL)
        secret = made.json()["secret"]
        refused = create(admin, name="", url=WEBHOOK_URL)
        later = [
            admin.get("/destinations/"),
            admin.get(f"/destinations/{made.json()['id']}/"),
            admin.patch(
                f"/destinations/{made.json()['id']}/",
                {"name": "Pager", "url": f"{WEBHOOK_URL}&more"},
                format="json",
            ),
        ]

    assert made.status_code == 201
    assert made["Cache-Control"] == "no-store"
    assert refused.status_code == 400
    row = Destination.objects.get(pk=made.json()["id"])
    assert credentials_of(row) == {"url": f"{WEBHOOK_URL}&more", "secret": secret}
    assert "destination_created" in caplog.text
    assert "destination_updated" in caplog.text
    seen = [
        str(row.config),
        refused.content.decode(),
        *logged(caplog),
        *(r.content.decode() for r in later),
        *(str(e.changes) for e in entries()),
    ]
    assert secrets_in(seen, "abc123secret", "xyz", secret) == []
    assert "secret" not in later[1].json()
    assert digests_in(seen, WEBHOOK_URL, f"{WEBHOOK_URL}&more") == []


def test_a_slack_url_shows_its_team_and_channel_never_its_token(
    admin, caplog, django_capture_on_commit_callbacks
):
    caplog.set_level(logging.DEBUG)

    with django_capture_on_commit_callbacks(execute=True):
        made = create(admin, type="slack", url=SLACK_URL)
    assert "destination_created" in caplog.text
    shown = admin.get(f"/destinations/{made.json()['id']}/").json()

    assert made.status_code == 201
    assert shown["url"] == "https://hooks.slack.com/services/T0123/B0456/…"
    row = Destination.objects.get(pk=shown["id"])
    seen = [str(row.config), *logged(caplog), *(str(e.changes) for e in entries())]
    assert secrets_in(seen, "abcSlackToken") == []
    assert digests_in(seen, SLACK_URL) == []


# --- C-T4: addresses that may not receive alerts -------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://postgres:5432/",
        "http://127.0.0.1/",
        "http://169.254.169.254/",
        "http://168.63.129.16/",
        "http://161.26.0.10/",
        "http://10.0.0.1/",
        "http://[::1]/",
        "http://[fec0::1]/",
        "http://api:8000/",
        "ftp://x.example/",
        "https://user:pw@hooks.example.com/",
        "http://nowhere.example/",
        "http://catcher:8000/hooks/x",
        "https://xn--99999999999.example/x",
    ],
)
@pytest.mark.parametrize("how", ["create", "change"])
def test_a_private_or_odd_address_is_refused_on_create_and_on_change(
    admin, dns, settings, url, how
):
    dns["postgres"] = ["172.18.0.3"]
    dns["api"] = ["172.18.0.4"]
    dns["catcher"] = ["172.18.0.5"]
    dns["nowhere.example"] = []
    settings.PULSE_ALLOWED_PRIVATE_HOSTS = {"api"}
    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = set()
    if how == "create":
        response = create(admin, url=url)
    else:
        made = create(admin, url=WEBHOOK_URL).json()
        response = admin.patch(
            f"/destinations/{made['id']}/", {"url": url}, format="json"
        )

    assert response.status_code == 400
    assert list(response.json()) == ["url"]


def test_catcher_is_accepted_only_through_the_destination_allow_list(
    admin, dns, settings
):
    dns["catcher"] = ["172.18.0.5"]
    settings.PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS = {"catcher"}

    made = create(admin, url="http://catcher:8000/hooks/x")
    changed = admin.patch(
        f"/destinations/{made.json()['id']}/",
        {"url": "http://catcher:8000/hooks/y"},
        format="json",
    )

    assert (made.status_code, changed.status_code) == (201, 200)


@pytest.mark.parametrize(
    "url",
    [
        "https://hooks.slack.com/other/x",
        "https://example.com/services/T0/B0/x",
        "https://hooks.slack.com/services/T0/B0",
        "https://hooks.slack.com/services/T0/B0/x/y",
        "https://hooks.slack.com/services/T0/B0/x?q=1",
        "https://hooks.slack.com/services/T0/B0/x/",
    ],
    ids=["other path", "other host", "two parts", "four parts", "query", "slash"],
)
def test_a_slack_url_off_the_base_is_refused(admin, url):
    response = create(admin, type="slack", url=url)

    assert response.status_code == 400
    assert list(response.json()) == ["url"]


# --- C-T5: email ---------------------------------------------------------------------


def test_email_is_refused_on_type_while_mail_is_off(admin, settings):
    settings.PULSE_EMAIL_HOST = ""

    response = create(admin, type="email", to="oncall@acme.test")

    assert response.status_code == 400
    assert list(response.json()) == ["type"]


@pytest.mark.parametrize(
    "to",
    [
        "not-an-address",
        "a@b.test\r\nBcc: c@d.test",
        '"Name" <a@b.test>',
        f"{'a' * 248}@b.test",
    ],
    ids=["no @", "header injection", "display name", "255 characters"],
)
def test_a_bad_address_is_refused_on_to(admin, mail_on, to):
    response = create(admin, type="email", to=to)

    assert response.status_code == 400
    assert list(response.json()) == ["to"]


def test_the_domain_is_lowercased_and_the_local_part_kept(admin, mail_on):
    made = create(admin, type="email", to="A@Example.TEST")

    assert made.json()["to"] == "A@example.test"


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"type": "webhook", "url": WEBHOOK_URL, "to": "a@b.test"}, "to"),
        ({"type": "email", "to": "a@b.test", "url": WEBHOOK_URL}, "url"),
        ({"type": "pager", "url": WEBHOOK_URL}, "type"),
    ],
    ids=["to on a webhook", "url on an email", "unknown type"],
)
def test_a_field_of_another_type_is_refused_naming_it(admin, mail_on, body, field):
    response = create(admin, **body)

    assert response.status_code == 400
    assert field in response.json()


# --- C-T6: a recent password ---------------------------------------------------------


def test_a_new_url_needs_a_recent_password_after_the_404_and_the_400(
    admin, stale_admin
):
    made = create(admin, url=WEBHOOK_URL).json()
    place = f"/destinations/{made['id']}/"

    unknown = stale_admin.patch(
        "/destinations/999999/", {"url": WEBHOOK_URL}, format="json"
    )
    bad = stale_admin.patch(place, {"url": "http://127.0.0.1/"}, format="json")
    good = stale_admin.patch(
        place, {"url": "https://hooks.example.com/new"}, format="json"
    )
    name_only = stale_admin.patch(place, {"name": "Pager"}, format="json")

    assert (unknown.status_code, bad.status_code) == (404, 400)
    assert (good.status_code, good.json()) == (403, REAUTH_REQUIRED)
    assert name_only.status_code == 200


def test_a_new_address_needs_a_recent_password(admin, stale_admin, mail_on):
    made = create(admin, type="email", to="oncall@acme.test").json()

    response = stale_admin.patch(
        f"/destinations/{made['id']}/", {"to": "other@acme.test"}, format="json"
    )

    assert (response.status_code, response.json()) == (403, REAUTH_REQUIRED)


def test_with_a_recent_password_the_url_changes_and_the_secret_stays(admin):
    made = create(admin, url=WEBHOOK_URL).json()
    new_url = "https://hooks.example.com/new"

    response = admin.patch(
        f"/destinations/{made['id']}/", {"url": new_url}, format="json"
    )

    assert response.status_code == 200
    assert response.json()["url"] == "https://hooks.example.com/…"
    assert "secret" not in response.json()
    row = Destination.objects.get(pk=made["id"])
    assert credentials_of(row) == {"url": new_url, "secret": made["secret"]}


def test_the_type_cannot_change(admin):
    made = create(admin, url=WEBHOOK_URL).json()

    response = admin.patch(
        f"/destinations/{made['id']}/", {"type": "slack"}, format="json"
    )

    assert response.status_code == 400
    assert list(response.json()) == ["type"]


@pytest.mark.parametrize(
    "body",
    [{"url": WEBHOOK_URL}, {"url": "http://127.0.0.1/"}, {"name": ""}],
    ids=["good", "refused url", "blank name"],
)
def test_creating_needs_a_recent_password_before_the_body_is_read(stale_admin, body):
    response = create(stale_admin, **body)

    assert (response.status_code, response.json()) == (403, REAUTH_REQUIRED)
    assert not Destination.objects.exists()


def test_restoring_needs_a_recent_password_even_for_an_unknown_id(stale_admin, admin):
    gone = create_destination("Old", deleted=True)

    unknown = stale_admin.post("/destinations/999999/restore/")
    known = stale_admin.post(f"/destinations/{gone.pk}/restore/")
    done = admin.post(f"/destinations/{gone.pk}/restore/")

    assert (unknown.status_code, unknown.json()) == (403, REAUTH_REQUIRED)
    assert (known.status_code, known.json()) == (403, REAUTH_REQUIRED)
    assert done.status_code == 200


def test_a_member_hears_about_the_role_before_the_password(acme):
    stale_member = client_of(
        person("stale-member@example.com", Membership.Role.MEMBER),
        minutes_since_login=10,
    )

    created = create(stale_member, url=WEBHOOK_URL)
    restored = stale_member.post("/destinations/999999/restore/")

    assert (created.status_code, created.json()) == (403, ROLE_NOT_ALLOWED)
    assert (restored.status_code, restored.json()) == (403, ROLE_NOT_ALLOWED)


def test_delete_needs_a_recent_password_even_for_an_unknown_id(stale_admin, admin):
    made = create(admin, url=WEBHOOK_URL).json()

    unknown = stale_admin.delete("/destinations/999999/")
    known = stale_admin.delete(f"/destinations/{made['id']}/")
    done = admin.delete(f"/destinations/{made['id']}/?confirm=true")

    assert (unknown.status_code, unknown.json()) == (403, REAUTH_REQUIRED)
    assert (known.status_code, known.json()) == (403, REAUTH_REQUIRED)
    assert done.status_code == 204


# --- C-T7: delete and restore --------------------------------------------------------


def test_a_deleted_destination_waits_its_grace_period_and_comes_back_as_it_was(
    admin, settings
):
    made = create(admin, url=WEBHOOK_URL).json()
    admin.patch(f"/destinations/{made['id']}/", {"status": "inactive"}, format="json")
    place = f"/destinations/{made['id']}/"

    assert admin.delete(place + "?confirm=true").status_code == 204

    assert admin.get("/destinations/").json()["results"] == []
    assert admin.get(place).status_code == 404
    assert admin.patch(place, {"name": "x"}, format="json").status_code == 404
    assert admin.delete(place).status_code == 404
    (deleted,) = admin.get("/destinations/deleted/").json()["results"]
    row = Destination.objects.get(pk=made["id"])
    assert row.deleted_at is not None
    assert row.purge_after == row.deleted_at + timedelta(days=settings.PULSE_GRACE_DAYS)
    assert deleted["id"] == made["id"]

    restored = admin.post(f"{place}restore/")

    assert restored.status_code == 200
    assert restored.json()["status"] == "inactive"
    assert [r["id"] for r in admin.get("/destinations/").json()["results"]] == [
        made["id"]
    ]
    assert admin.get("/destinations/deleted/").json()["results"] == []


def test_past_purge_after_it_cannot_be_restored_though_no_purge_ran(admin):
    gone = create_destination("Old", deleted=True)
    Destination.objects.filter(pk=gone.pk).update(
        purge_after=Now() - timedelta(seconds=1)
    )

    response = admin.post(f"/destinations/{gone.pk}/restore/")

    assert response.status_code == 404
    assert Destination.objects.filter(pk=gone.pk).exists()
    assert admin.get("/destinations/deleted/").json()["results"] == []


def test_a_grace_days_change_keeps_the_purge_after_already_stored(admin, settings):
    settings.PULSE_GRACE_DAYS = 7
    made = create(admin, url=WEBHOOK_URL).json()
    admin.delete(f"/destinations/{made['id']}/?confirm=true")
    gone = Destination.objects.get(pk=made["id"])
    assert gone.deleted_at is not None
    kept = gone.deleted_at + timedelta(days=7)
    settings.PULSE_GRACE_DAYS = 30

    (listed,) = admin.get("/destinations/deleted/").json()["results"]

    assert datetime.fromisoformat(listed["purge_after"]) == kept
    assert Destination.objects.get(pk=made["id"]).purge_after == kept


def test_a_name_is_taken_while_live_and_free_once_deleted(admin, globex):
    first = create(admin, url=WEBHOOK_URL).json()
    taken = create(admin, url=WEBHOOK_URL)

    assert taken.status_code == 409
    assert taken.json() == {"detail": 'A destination named "On-call" exists.'}
    with globex:
        create_destination("On-call")
    assert admin.delete(f"/destinations/{first['id']}/?confirm=true").status_code == 204
    second = create(admin, url=WEBHOOK_URL)
    assert second.status_code == 201

    restore = admin.post(f"/destinations/{first['id']}/restore/")

    assert restore.status_code == 409


def test_of_two_deleted_under_one_name_only_one_comes_back(admin):
    first = create_destination("On-call", deleted=True)
    second = create_destination("On-call", deleted=True)

    assert admin.post(f"/destinations/{first.pk}/restore/").status_code == 200
    assert admin.post(f"/destinations/{second.pk}/restore/").status_code == 409


def test_a_rename_onto_a_taken_name_is_409(admin):
    create_destination("Taken")
    made = create(admin, url=WEBHOOK_URL).json()

    response = admin.patch(
        f"/destinations/{made['id']}/", {"name": "Taken"}, format="json"
    )

    assert response.status_code == 409


# --- C-T8: the audit log -------------------------------------------------------------


def test_each_change_writes_one_entry_with_only_what_changed(admin):
    made = create(admin, url=WEBHOOK_URL).json()
    place = f"/destinations/{made['id']}/"
    admin.patch(place, {"name": "Pager"}, format="json")
    admin.patch(place, {"url": "https://hooks.example.com/new"}, format="json")
    admin.delete(place + "?confirm=true")
    admin.post(f"{place}restore/")

    created, renamed, moved, deleted, restored = entries()

    assert {e.target_id for e in entries()} == {made["id"]}
    assert {e.actor_email for e in entries()} == {"admin@example.com"}
    assert {e.actor_role for e in entries()} == {"admin"}
    assert created.action == "destination.created"
    assert created.changes["config"] == {
        "after": {"url": "https://hooks.example.com/…"}
    }
    assert renamed.changes == {"name": {"before": "On-call", "after": "Pager"}}
    assert moved.changes == {"credentials_changed": {"after": True}}
    assert (deleted.action, restored.action) == (
        "destination.deleted",
        "destination.restored",
    )
    assert (
        secrets_in(
            [str(e.changes) for e in entries()], "abc123secret", "xyz", made["secret"]
        )
        == []
    )


@pytest.mark.parametrize(
    "body",
    [{}, {"name": "On-call"}, {"url": WEBHOOK_URL}, {"status": "active"}],
    ids=["empty", "same name", "same url", "same status"],
)
def test_a_change_that_changes_nothing_writes_no_entry(admin, body):
    made = create(admin, url=WEBHOOK_URL).json()
    before = Destination.objects.get(pk=made["id"])

    response = admin.patch(f"/destinations/{made['id']}/", body, format="json")

    assert response.status_code == 200
    assert [e.action for e in entries()] == ["destination.created"]
    after = Destination.objects.get(pk=made["id"])
    assert after.credentials_ciphertext == before.credentials_ciphertext


def test_a_refused_request_writes_no_entry(admin, member_in_no_team, stale_admin):
    made = create(admin, url=WEBHOOK_URL).json()
    place = f"/destinations/{made['id']}/"

    member_in_no_team.patch(place, {"name": "x"}, format="json")
    stale_admin.patch(place, {"url": "https://hooks.example.com/new"}, format="json")
    stale_admin.delete(place)
    create(admin, url="http://127.0.0.1/")
    create(admin, url=WEBHOOK_URL)

    assert [e.action for e in entries()] == ["destination.created"]


def test_a_new_url_for_a_webhook_no_key_opens_is_a_409_and_changes_nothing(
    admin, settings
):
    made = create(admin, url=WEBHOOK_URL).json()
    settings.PULSE_SECRETS_KEY = Fernet.generate_key().decode()
    settings.PULSE_SECRETS_KEY_PREVIOUS = ""
    before = Destination.objects.get(pk=made["id"])

    response = admin.patch(
        f"/destinations/{made['id']}/",
        {"url": "https://hooks.example.com/new"},
        format="json",
    )
    renamed = admin.patch(
        f"/destinations/{made['id']}/", {"name": "Pager"}, format="json"
    )

    assert response.status_code == 409
    assert response.json() == {
        "detail": f"Destination {made['id']} was sealed with a key Pulse no longer "
        "has, so its URL cannot be changed. Delete it and create it again."
    }
    after = Destination.objects.get(pk=made["id"])
    assert after.credentials_ciphertext == before.credentials_ciphertext
    assert renamed.status_code == 200
    assert admin.delete(f"/destinations/{made['id']}/?confirm=true").status_code == 204


def test_a_slack_url_no_key_opens_is_replaced_by_a_new_one(admin, settings):
    """Slack keeps nothing of its old credentials, so a new URL repairs it."""
    made = create(admin, type="slack", url=SLACK_URL).json()
    settings.PULSE_SECRETS_KEY = new_key = Fernet.generate_key().decode()
    settings.PULSE_SECRETS_KEY_PREVIOUS = ""
    new_url = "https://hooks.slack.com/services/T1/B1/new"

    response = admin.patch(
        f"/destinations/{made['id']}/", {"url": new_url}, format="json"
    )

    assert response.status_code == 200
    row = Destination.objects.get(pk=made["id"])
    assert row.key_id == encryption.key_id_of(new_key)
    assert credentials_of(row) == {"url": new_url}


@pytest.mark.parametrize(
    ("type_", "old", "new"),
    [
        ("webhook", *SAME_SHORT_SHA256),
        ("slack", SLACK_URL, "https://hooks.slack.com/services/T0123/B0456/other"),
    ],
)
def test_a_new_url_shown_as_the_old_one_is_kept_and_recorded_once(
    admin, type_, old, new
):
    made = create(admin, type=type_, url=old).json()
    place = f"/destinations/{made['id']}/"

    changed = admin.patch(place, {"url": new}, format="json")
    again = admin.patch(place, {"url": new}, format="json")

    assert (changed.status_code, again.status_code) == (200, 200)
    opened = credentials_of(Destination.objects.get(pk=made["id"]))
    assert opened is not None and opened["url"] == new
    _, *updates = entries()
    assert [(e.action, e.changes) for e in updates] == [
        ("destination.updated", {"credentials_changed": {"after": True}})
    ]


def test_a_fingerprint_a_row_still_holds_is_not_recorded(admin):
    """A build from before notifications 0009, still running, can write one."""
    made = create(admin, url=WEBHOOK_URL).json()
    place = f"/destinations/{made['id']}/"
    row = Destination.objects.filter(pk=made["id"])
    row.update(config={"url": "https://hooks.example.com/…", "url_fingerprint": "x"})

    admin.patch(place, {"url": WEBHOOK_URL}, format="json")
    assert len(entries()) == 1
    admin.delete(place + "?confirm=true")

    assert entries()[-1].changes["config"] == {
        "before": {"url": "https://hooks.example.com/…"}
    }


def test_a_url_moved_to_another_host_records_both_hosts(admin):
    made = create(admin, url=WEBHOOK_URL).json()

    admin.patch(
        f"/destinations/{made['id']}/",
        {"url": "https://alerts.example.net/new-token"},
        format="json",
    )

    assert entries()[-1].changes == {
        "config": {
            "before": {"url": "https://hooks.example.com/…"},
            "after": {"url": "https://alerts.example.net/…"},
        },
        "credentials_changed": {"after": True},
    }


def test_a_new_address_records_the_address_and_no_credentials(admin, mail_on):
    made = create(admin, type="email", to="ops@acme.test").json()
    place = f"/destinations/{made['id']}/"

    admin.patch(place, {"to": "oncall@acme.test"}, format="json")
    admin.patch(place, {"to": "oncall@acme.test"}, format="json")

    _, *updates = entries()
    assert [e.changes for e in updates] == [
        {
            "config": {
                "before": {"to": "ops@acme.test"},
                "after": {"to": "oncall@acme.test"},
            }
        }
    ]


def test_restore_asks_the_password_only_of_a_post(stale_admin):
    gone = create_destination("Old", deleted=True)
    place = f"/destinations/{gone.pk}/restore/"

    assert stale_admin.options(place).status_code == 200
    assert stale_admin.get(place).status_code == 405


def test_switching_a_destination_back_on_needs_a_recent_password(admin, stale_admin):
    made = create(admin, url=WEBHOOK_URL).json()
    place = f"/destinations/{made['id']}/"

    off = stale_admin.patch(place, {"status": "inactive"}, format="json")
    on = stale_admin.patch(place, {"status": "active"}, format="json")
    unknown = stale_admin.patch(
        "/destinations/999999/", {"status": "active"}, format="json"
    )
    bad = stale_admin.patch(place, {"status": "active", "name": ""}, format="json")
    still_off = Destination.objects.get(pk=made["id"]).status
    back_on = admin.patch(place, {"status": "active"}, format="json")
    again = stale_admin.patch(place, {"status": "active"}, format="json")

    assert off.status_code == 200
    assert (on.status_code, on.json()) == (403, REAUTH_REQUIRED)
    assert (unknown.status_code, bad.status_code) == (404, 400)
    assert still_off == "inactive"
    assert back_on.json()["status"] == "active"
    assert again.status_code == 200


# --- a role changed while the change waits --------------------------------------------------


def demoted_when_the_lock_is_taken(monkeypatch, membership: Membership) -> None:
    """Between the request's own check of the role and the service's, under the
    organization's lock."""
    lock = members.lock_this_organization

    def demoted_meanwhile() -> Organization:
        Membership.objects.filter(pk=membership.pk).update(role=Membership.Role.MEMBER)
        return lock()

    monkeypatch.setattr(members, "lock_this_organization", demoted_meanwhile)


@pytest.mark.parametrize("what", ["create", "restore"])
def test_an_admin_demoted_while_the_change_waits_changes_nothing(
    acme, monkeypatch, what
):
    demoted = person("demoted@example.com", Membership.Role.ADMIN)
    client = client_of(demoted)
    gone = create_destination("old", deleted=True)
    demoted_when_the_lock_is_taken(monkeypatch, demoted)

    if what == "create":
        body = {"name": "new", "type": "webhook", "url": "https://hooks.example.com/x"}
        response = client.post("/destinations/", body, format="json")
    else:
        response = client.post(f"/destinations/{gone.pk}/restore/")

    assert response.status_code == 403
    assert response.json()["code"] == "role_not_allowed"
    assert not Destination.objects.alive().exists()
    assert not AuditEvent.objects.filter(target_type="destination").exists()
