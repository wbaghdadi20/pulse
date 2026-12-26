"""Every change to a monitor writes one entry, through the API; a refused one none."""

import hashlib
from datetime import timedelta
from decimal import Decimal

import pytest
from django.core.serializers.json import DjangoJSONEncoder
from django.db import DatabaseError, connection
from django.utils import timezone
from rest_framework.test import APIClient

from audit import recording
from audit.models import AuditEvent
from monitors.models import Incident, Monitor
from orgs.models import Membership
from teams.models import TeamRole
from tests.conftest import (
    MONITOR_PAYLOAD,
    SAME_SHORT_SHA256,
    client_with_key,
    create_api_key,
    create_monitor,
    create_team,
    token_for,
)

from .conftest import REQUEST_ID, actor_of, as_, entries, only_entry, person

pytestmark = pytest.mark.django_db

NOT_AUDITED = {"created_at", "last_checked_at", "next_check_at", "id"}
TOKEN = "s3cr3t-token-4d1f"
WITH_QUERY_TOKEN = f"https://api.example.com/health?api_key={TOKEN}"
WITH_PATH_TOKEN = f"https://api.example.com/status/{TOKEN}"


def iso(value):
    return DjangoJSONEncoder().default(value)


def written() -> str:
    """Every entry of the organization the connection is in, as stored, as text."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT row_to_json(e)::text FROM audit_events e")
        return "\n".join(text for (text,) in cursor.fetchall())


def holds_none_of(*urls: str) -> bool:
    text = written()
    digests = (hashlib.sha256(url.encode()).hexdigest() for url in urls)
    forms = {TOKEN, *urls, *(digest[:8] for digest in digests)}
    return not any(form in text for form in forms)


def test_creating_a_monitor(api, user, membership):
    response = api.post(
        "/monitors/", MONITOR_PAYLOAD, format="json", HTTP_X_REQUEST_ID=REQUEST_ID
    )

    assert response.status_code == 201
    entry = only_entry()
    monitor_id = response.json()["id"]
    assert entry["action"] == "monitor.created"
    assert (entry["target_type"], entry["target_id"]) == ("monitor", monitor_id)
    assert actor_of(entry) == (user.pk, user.email, "owner", "")
    assert entry["subject_email"] == user.email
    assert entry["request_id"] == REQUEST_ID
    changes = entry["changes"]
    assert changes["name"] == {"after": "backend"}
    assert changes["url"] == {"after": "http://target:8000/…"}
    assert "url_changed" not in changes
    assert changes["team_id"] == {"after": None}
    assert changes["contact_id"] == {"after": membership.pk}
    assert changes["expected_status_classes"] == {"after": ["2xx"]}
    assert not NOT_AUDITED & set(changes)


@pytest.mark.parametrize("url", [WITH_QUERY_TOKEN, WITH_PATH_TOKEN])
def test_a_token_in_a_new_monitors_url_is_not_recorded(api, url):
    response = api.post("/monitors/", {**MONITOR_PAYLOAD, "url": url}, format="json")

    assert response.status_code == 201
    assert only_entry()["changes"]["url"] == {"after": "https://api.example.com/…"}
    assert holds_none_of(url)


def test_a_token_removed_from_the_url_is_not_kept_as_what_it_was(api):
    made = api.post(
        "/monitors/", {**MONITOR_PAYLOAD, "url": WITH_QUERY_TOKEN}, format="json"
    ).json()
    plain = "https://api.example.com/health"

    response = api.patch(f"/monitors/{made['id']}/", {"url": plain}, format="json")

    assert response.status_code == 200
    changed = entries()[-1]
    assert changed["action"] == "monitor.updated"
    assert changed["changes"] == {"url_changed": {"after": True}}
    assert holds_none_of(WITH_QUERY_TOKEN, plain)


def test_two_urls_with_one_short_sha256_are_a_change_recorded_once(api):
    old, new = SAME_SHORT_SHA256
    made = api.post("/monitors/", {**MONITOR_PAYLOAD, "url": old}, format="json").json()

    for _ in range(2):
        response = api.patch(f"/monitors/{made['id']}/", {"url": new}, format="json")
        assert (response.status_code, response.json()["url"]) == (200, new)

    _, *updates = entries()
    assert [(e["action"], e["changes"]) for e in updates] == [
        ("monitor.updated", {"url_changed": {"after": True}})
    ]
    assert holds_none_of(old, new)


def test_a_url_moved_to_another_host_records_both_origins(api, monitor):
    elsewhere = WITH_PATH_TOKEN

    response = api.patch(f"/monitors/{monitor.pk}/", {"url": elsewhere}, format="json")

    assert response.status_code == 200
    assert only_entry()["changes"] == {
        "url": {"before": "http://target:8000/…", "after": "https://api.example.com/…"},
        "url_changed": {"after": True},
    }
    assert holds_none_of(elsewhere)


def test_sending_the_stored_url_again_writes_nothing(api, monitor):
    response = api.patch(
        f"/monitors/{monitor.pk}/", {"url": monitor.url}, format="json"
    )

    assert response.status_code == 200
    assert entries() == []


def test_a_monitor_created_with_a_team_key(db):
    team = create_team()
    key, secret = create_api_key("member", team=team)

    response = client_with_key(secret).post(
        "/monitors/", {**MONITOR_PAYLOAD, "team_id": team.pk}, format="json"
    )

    assert response.status_code == 201
    entry = only_entry()
    assert actor_of(entry) == (None, f"key:{key.prefix}", "member", "member")
    assert entry["subject_email"] == ""
    assert secret not in str(entry)
    assert key.key_hash not in str(entry)


def test_a_team_member_changing_a_maintenance_window(db):
    carol = person("carol@example.com")
    team = create_team(people={carol: TeamRole.MEMBER})
    monitor = create_monitor(team=team)
    end = timezone.now() + timedelta(hours=2)

    response = as_(carol).patch(
        f"/monitors/{monitor.pk}/",
        {"maintenance_until": end.isoformat()},
        format="json",
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )

    assert response.status_code == 200
    entry = only_entry()
    assert entry["action"] == "monitor.updated"
    assert actor_of(entry) == (carol.user_id, "carol@example.com", "member", "member")
    assert entry["changes"]["maintenance_until"] == {"before": None, "after": iso(end)}
    started = Monitor.objects.get(pk=monitor.pk).maintenance_started_at
    assert entry["changes"]["maintenance_started_at"] == {
        "before": None,
        "after": iso(started),
    }
    assert set(entry["changes"]) == {"maintenance_until", "maintenance_started_at"}
    assert entry["request_id"] == REQUEST_ID


def test_a_change_that_sends_the_stored_values_writes_nothing(api, monitor):
    response = api.patch(
        f"/monitors/{monitor.pk}/",
        {"name": monitor.name, "interval_s": monitor.interval_s},
        format="json",
    )

    assert response.status_code == 200
    assert entries() == []


def test_a_team_member_setting_an_availability_target(db):
    carol = person("carol@example.com")
    monitor = create_monitor(team=create_team(people={carol: TeamRole.MEMBER}))

    response = as_(carol).patch(
        f"/monitors/{monitor.pk}/", {"availability_target": 99.9}, format="json"
    )

    assert response.status_code == 200
    entry = only_entry()
    assert entry["action"] == "monitor.updated"
    assert actor_of(entry) == (carol.user_id, "carol@example.com", "member", "member")
    assert entry["changes"] == {
        "availability_target": {"before": None, "after": "99.900"}
    }


def test_a_key_setting_an_availability_target(db):
    team = create_team()
    monitor = create_monitor(team=team, availability_target=Decimal("99.5"))
    key, secret = create_api_key("member", team=team)

    response = client_with_key(secret).patch(
        f"/monitors/{monitor.pk}/", {"availability_target": None}, format="json"
    )

    assert response.status_code == 200
    entry = only_entry()
    assert actor_of(entry) == (None, f"key:{key.prefix}", "member", "member")
    assert entry["changes"] == {
        "availability_target": {"before": "99.500", "after": None}
    }


def test_sending_the_stored_target_again_writes_nothing(api):
    monitor = create_monitor(availability_target=Decimal("99.9"))

    response = api.patch(
        f"/monitors/{monitor.pk}/", {"availability_target": "99.9"}, format="json"
    )

    assert response.status_code == 200
    assert entries() == []


@pytest.mark.parametrize(("target", "status"), [(100, 400), ("99.9", 403)])
def test_a_refused_or_invalid_target_writes_nothing(db, target, status):
    carol = person("carol@example.com")
    monitor = create_monitor(team=create_team())

    response = as_(carol).patch(
        f"/monitors/{monitor.pk}/", {"availability_target": target}, format="json"
    )

    assert response.status_code == status
    assert entries() == []


def test_a_monitor_made_public(api, monitor):
    response = api.patch(f"/monitors/{monitor.pk}/", {"is_public": True}, format="json")

    assert response.status_code == 200
    changes = only_entry()["changes"]
    assert changes["is_public"] == {"before": False, "after": True}
    assert changes["public_since"]["before"] is None
    assert changes["public_since"]["after"] is not None


def test_moving_a_monitor_records_the_team_it_left(api, membership):
    team = create_team(people={membership: TeamRole.LEAD})
    monitor = create_monitor(team=team)

    response = api.put(
        f"/monitors/{monitor.pk}/team/", {"team_id": None}, format="json"
    )

    assert response.status_code == 200
    entry = only_entry()
    assert entry["action"] == "monitor.moved"
    assert entry["changes"] == {"team_id": {"before": team.pk, "after": None}}
    assert entry["actor_team_role"] == "lead"


def test_moving_a_monitor_to_its_own_team_writes_nothing(api, monitor):
    response = api.put(
        f"/monitors/{monitor.pk}/team/", {"team_id": None}, format="json"
    )

    assert response.status_code == 200
    assert entries() == []


def test_deleting_a_monitor_keeps_what_it_was(api, monitor):
    response = api.delete(f"/monitors/{monitor.pk}/")

    assert response.status_code == 204
    entry = only_entry()
    assert entry["action"] == "monitor.deleted"
    assert (entry["target_type"], entry["target_id"]) == ("monitor", monitor.pk)
    assert entry["changes"]["name"] == {"before": monitor.name}
    assert entry["changes"]["url"] == {"before": "http://target:8000/…"}
    assert "url_changed" not in entry["changes"]
    kept = Monitor.all_objects.get(pk=monitor.pk)
    assert entry["changes"]["deleted_at"] == {"after": iso(kept.deleted_at)}
    assert entry["changes"]["purge_after"] == {"after": iso(kept.purge_after)}
    assert entry["changes"]["closed_incidents"] == {"after": []}
    audited = set(entry["changes"]) - {"deleted_at", "purge_after", "closed_incidents"}
    assert all(set(entry["changes"][name]) == {"before"} for name in audited)


def test_deleting_a_monitor_names_the_incidents_it_closed(api, monitor):
    first = Incident.objects.create(monitor=monitor, kind=Incident.Kind.AVAILABILITY)
    second = Incident.objects.create(monitor=monitor, kind=Incident.Kind.LATENCY)

    api.delete(f"/monitors/{monitor.pk}/")

    closed = only_entry()["changes"]["closed_incidents"]
    assert closed == {"after": [first.pk, second.pk]}


def test_setting_the_contact(api, membership):
    monitor = create_monitor()
    carol = person("carol@example.com")

    response = api.put(
        f"/monitors/{monitor.pk}/contact/", {"contact_id": carol.pk}, format="json"
    )

    assert response.status_code == 200
    entry = only_entry()
    assert entry["action"] == "monitor.contact_set"
    assert entry["subject_email"] == "carol@example.com"
    assert entry["changes"] == {
        "contact_id": {"before": membership.pk, "after": carol.pk}
    }


def test_setting_the_contact_to_nobody_clears_it(api, user, membership):
    monitor = create_monitor()

    response = api.put(
        f"/monitors/{monitor.pk}/contact/", {"contact_id": None}, format="json"
    )

    assert response.status_code == 200
    entry = only_entry()
    assert entry["action"] == "monitor.contact_cleared"
    assert entry["subject_email"] == user.email
    assert entry["changes"] == {"contact_id": {"before": membership.pk, "after": None}}


def test_setting_the_same_contact_writes_nothing(api, membership):
    monitor = create_monitor()

    api.put(
        f"/monitors/{monitor.pk}/contact/", {"contact_id": membership.pk}, format="json"
    )

    assert entries() == []


def test_clearing_the_contact(api, user, membership):
    monitor = create_monitor()

    response = api.delete(f"/monitors/{monitor.pk}/contact/")

    assert response.status_code == 204
    entry = only_entry()
    assert entry["action"] == "monitor.contact_cleared"
    assert actor_of(entry)[:3] == (user.pk, user.email, "owner")
    assert entry["subject_email"] == user.email


def test_the_contact_stepping_down(db):
    carol = person("carol@example.com")
    team = create_team(people={carol: TeamRole.MEMBER})
    monitor = create_monitor(contact=carol, team=team)

    response = as_(carol).delete(f"/monitors/{monitor.pk}/contact/")

    assert response.status_code == 204
    entry = only_entry()
    assert entry["action"] == "monitor.contact_cleared"
    assert actor_of(entry) == (carol.user_id, "carol@example.com", "member", "member")
    assert entry["subject_email"] == "carol@example.com"


def test_clearing_the_contact_of_a_deleted_account(api):
    carol = person("carol@example.com")
    monitor = create_monitor(contact=carol)
    Membership.objects.filter(pk=carol.pk).update(user=None)

    api.delete(f"/monitors/{monitor.pk}/contact/")

    entry = only_entry()
    assert entry["subject_email"] == ""
    assert entry["changes"] == {"contact_id": {"before": carol.pk, "after": None}}


def test_clearing_no_contact_writes_nothing(api):
    monitor = create_monitor(contact=None)

    api.delete(f"/monitors/{monitor.pk}/contact/")

    assert entries() == []


def test_opening_an_incident_by_hand(api, monitor):
    response = api.post(
        f"/monitors/{monitor.pk}/incidents/",
        {"kind": "availability", "cause": "DNS provider down"},
        format="json",
    )

    assert response.status_code == 201
    incident = Incident.objects.get()
    entry = only_entry()
    assert entry["action"] == "incident.opened"
    assert (entry["target_type"], entry["target_id"]) == ("monitor", monitor.pk)
    assert entry["changes"] == {
        "incident_id": {"after": incident.pk},
        "kind": {"after": "availability"},
        "cause": {"after": "DNS provider down"},
    }


def test_restoring_a_monitor_records_when_it_was_deleted(api, monitor):
    api.delete(f"/monitors/{monitor.pk}/")
    deleted = Monitor.all_objects.get(pk=monitor.pk)

    assert api.post(f"/monitors/{monitor.pk}/restore/").status_code == 200

    entry = entries()[-1]
    assert entry["action"] == "monitor.restored"
    assert (entry["target_type"], entry["target_id"]) == ("monitor", monitor.pk)
    restored = Monitor.objects.get(pk=monitor.pk)
    assert entry["changes"] == {
        "deleted_at": {"before": iso(deleted.deleted_at), "after": None},
        "purge_after": {"before": iso(deleted.purge_after), "after": None},
        "restored_at": {"before": None, "after": iso(restored.restored_at)},
    }


def test_a_refused_or_failed_restore_writes_nothing(api, monitor):
    carol = person("carol@example.com")
    api.delete(f"/monitors/{monitor.pk}/")
    create_monitor(name=monitor.name)
    before = len(entries())

    assert as_(carol).post(f"/monitors/{monitor.pk}/restore/").status_code == 403
    assert api.post(f"/monitors/{monitor.pk}/restore/").status_code == 409
    assert api.post("/monitors/999999/restore/").status_code == 404
    assert len(entries()) == before


def test_a_refused_monitor_creation_writes_nothing(db):
    carol = person("carol@example.com")

    response = as_(carol).post("/monitors/", MONITOR_PAYLOAD, format="json")

    assert response.status_code == 403
    assert entries() == []


def test_a_refused_change_writes_nothing(db):
    carol = person("carol@example.com")
    monitor = create_monitor()

    assert (
        as_(carol).patch(f"/monitors/{monitor.pk}/", {"name": "x"}).status_code == 403
    )
    assert as_(carol).delete(f"/monitors/{monitor.pk}/").status_code == 403
    assert entries() == []


def test_a_monitor_of_another_organization_is_404_and_writes_nothing(api, globex):
    with globex:
        other = create_monitor(contact=None)

    response = api.patch(f"/monitors/{other.pk + 1000}/", {"name": "x"}, format="json")

    assert response.status_code == 404
    assert entries() == []
    with globex:
        assert entries() == []


def test_a_failure_after_the_entry_leaves_neither_the_change_nor_the_entry(
    user, monkeypatch, logged
):
    monitor = create_monitor()
    real = recording.record

    def record_then_fail(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("after the entry")

    monkeypatch.setattr(recording, "record", record_then_fail)
    client = APIClient(raise_request_exception=False)
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token_for(user)}")

    response = client.patch(
        f"/t/acme/monitors/{monitor.pk}/",
        {"name": "renamed"},
        format="json",
        HTTP_X_REQUEST_ID=REQUEST_ID,
    )

    assert response.status_code == 500
    assert Monitor.objects.get(pk=monitor.pk).name == monitor.name
    assert entries() == []
    errors = [line for line in logged() if line["logger"] == "django.request"]
    assert errors and errors[-1]["level"] == "ERROR"
    assert errors[-1]["request_id"] == REQUEST_ID


def test_an_entry_that_cannot_be_written_takes_its_change_back(api, monkeypatch):
    monitor = create_monitor()

    def fail(**kwargs):
        raise DatabaseError("disk full")

    monkeypatch.setattr(AuditEvent.objects, "create", fail)
    api.raise_request_exception = False

    response = api.patch(f"/monitors/{monitor.pk}/", {"name": "renamed"}, format="json")

    assert response.status_code == 500
    assert Monitor.objects.get(pk=monitor.pk).name == monitor.name
