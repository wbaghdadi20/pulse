"""API tests against the real (test) database.

Every test here hits Postgres through the full stack: URL routing, DRF view,
serializer, service, ORM. Slower than the pure tests, but the only way to test
what the database enforces (unique names, one open incident).
"""

import json
from datetime import timedelta

import pytest
from django.db import IntegrityError
from django.urls import reverse
from django.utils import timezone
from rest_framework.renderers import JSONRenderer

from monitors.models import NEVER_DUE, Alert, Check, CheckHour, Incident, Monitor
from tests.conftest import MONITOR_PAYLOAD, create_monitor
from tests.monitors.test_daily_figures import alive_from

pytestmark = pytest.mark.django_db  # every test in this file may use the database


# --- create --------------------------------------------------------------------


def test_create_returns_201_and_the_monitor(api):
    response = api.post(reverse("monitor-list"), MONITOR_PAYLOAD, format="json")

    assert response.status_code == 201
    body = response.json()
    assert body["name"] == "backend"
    assert body["method"] == "GET"  # default filled in
    assert body["expected_status"] == {"classes": ["2xx"], "codes": []}
    assert Monitor.objects.filter(pk=body["id"]).exists()


def test_create_with_invalid_input_returns_400_per_field(api):
    bad = {**MONITOR_PAYLOAD, "url": "ftp://x", "timeout_s": 99, "interval_s": 1}
    response = api.post(reverse("monitor-list"), bad, format="json")

    assert response.status_code == 400
    assert set(response.json()) == {"url", "timeout_s", "interval_s"}


def test_create_accepts_docker_hostnames(api):
    payload = {**MONITOR_PAYLOAD, "url": "http://django:8000/ht/"}
    assert api.post(reverse("monitor-list"), payload, format="json").status_code == 201


def test_create_with_assertions_stores_and_returns_them(api):
    payload = {**MONITOR_PAYLOAD, "assertions": {"Database(alias='default')": "OK"}}
    response = api.post(reverse("monitor-list"), payload, format="json")

    assert response.status_code == 201
    assert response.json()["assertions"] == {"Database(alias='default')": "OK"}
    assert Monitor.objects.get().assertions == {"Database(alias='default')": "OK"}


def test_assertions_default_to_null(api):
    response = api.post(reverse("monitor-list"), MONITOR_PAYLOAD, format="json")
    assert response.json()["assertions"] is None


@pytest.mark.parametrize(
    "bad",
    [
        ["DatabaseBackend"],  # a list, not an object
        {},  # nothing to assert
        {"DatabaseBackend": 1},  # expected value must be a string
        {"DatabaseBackend": {"status": "OK"}},  # no nesting
    ],
)
def test_malformed_assertions_return_400(api, bad):
    payload = {**MONITOR_PAYLOAD, "assertions": bad}
    response = api.post(reverse("monitor-list"), payload, format="json")
    assert response.status_code == 400
    assert set(response.json()) == {"assertions"}


def assertions_of(size: int, character: str = "a") -> dict[str, str]:
    """{"k": "aaa…"}, `size` bytes as an answer writes it."""
    empty = len('{"k":""}')
    count, left = divmod(size - empty, len(character.encode()))
    return {"k": character * count + "a" * left}


@pytest.mark.parametrize("character", ["a", "é", "\U0001f600"])
def test_assertions_take_2048_bytes_and_not_one_more(api, monitor, character):
    path = reverse("monitor-detail", args=[monitor.pk])
    most = assertions_of(2048, character)

    kept = api.patch(path, {"assertions": most}, format="json")
    refused = api.patch(path, {"assertions": assertions_of(2049)}, format="json")

    assert kept.status_code == 200 and kept.json()["assertions"] == most
    text = json.dumps(most, ensure_ascii=False, separators=(",", ":"))
    assert len(text.encode()) == 2048 and text.encode() in kept.content
    assert refused.status_code == 400
    assert refused.json() == {
        "assertions": ["At most 2,048 bytes as JSON, all keys and values together."]
    }


@pytest.mark.parametrize(
    ("character", "bytes_answered"), [('"', 2), ("\x01", 6), ("\u2028", 6)]
)
def test_an_escaped_character_counts_as_answers_write_it(
    api, monitor, character, bytes_answered
):
    path = reverse("monitor-detail", args=[monitor.pk])
    room, left = divmod(2048 - len('{"k":""}'), bytes_answered)
    most = {"k": character * room + "a" * left}
    more = {"k": character * room + "a" * (left + 1)}

    kept = api.patch(path, {"assertions": most}, format="json")
    assert kept.status_code == 200 and len(JSONRenderer().render(most)) == 2048
    assert JSONRenderer().render(most) in kept.content
    assert api.patch(path, {"assertions": more}, format="json").status_code == 400


def test_twenty_assertions_as_long_as_real_ones_fit(api):
    longest_key = "Redis(db=0, host='shop-redis', port=6379)"
    value = "f03e522f-1f44-4062-9b55-9587f91c9c41"
    twenty = {f"{number:02}{longest_key[2:]}": value for number in range(20)}
    payload = {**MONITOR_PAYLOAD, "assertions": twenty}

    assert api.post(reverse("monitor-list"), payload, format="json").status_code == 201


@pytest.mark.parametrize("text", ["\x00", "\ud800"], ids=["NUL", "half a pair"])
@pytest.mark.parametrize(
    "of", [lambda t: {t: "OK"}, lambda t: {"k": t}, lambda t: {t: 1}]
)
def test_assertions_postgres_cannot_store_return_400(api, text, of):
    payload = json.dumps({**MONITOR_PAYLOAD, "assertions": of(text)})
    response = api.post(
        reverse("monitor-list"), payload, content_type="application/json"
    )
    assert response.status_code == 400
    assert set(response.json()) == {"assertions"}


def test_a_refusal_does_not_repeat_a_long_key(api):
    payload = {**MONITOR_PAYLOAD, "assertions": {"k" * 100_000: 1}}
    response = api.post(reverse("monitor-list"), payload, format="json")
    assert response.status_code == 400 and len(response.content) < 300


def test_a_monitor_stored_with_longer_assertions_stays_readable_and_editable(api):
    longer = assertions_of(70_000)
    path = reverse("monitor-detail", args=[create_monitor(assertions=longer).pk])

    assert api.get(path).json()["assertions"] == longer
    renamed = api.patch(path, {"name": "renamed"}, format="json")
    assert renamed.status_code == 200 and renamed.json()["assertions"] == longer
    sent_again = api.patch(path, {"assertions": longer}, format="json")
    assert sent_again.status_code == 400
    assert api.patch(path, {"assertions": None}, format="json").status_code == 200


def test_patch_with_invalid_input_returns_400(api, monitor):
    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]), {"timeout_s": 99}, format="json"
    )
    assert response.status_code == 400
    monitor.refresh_from_db()
    assert monitor.timeout_s == 5  # unchanged


def test_duplicate_name_returns_409(api, monitor):
    response = api.post(reverse("monitor-list"), MONITOR_PAYLOAD, format="json")

    assert response.status_code == 409
    assert response.json() == {"detail": 'A monitor named "backend" already exists.'}
    assert Monitor.objects.count() == 1


# --- read ----------------------------------------------------------------------


def test_get_one(api, monitor):
    response = api.get(reverse("monitor-detail", args=[monitor.pk]))
    assert response.status_code == 200
    assert response.json()["id"] == monitor.pk


@pytest.mark.parametrize("method", ["get", "patch", "delete"])
def test_unknown_monitor_returns_404(api, method):
    response = getattr(api, method)(reverse("monitor-detail", args=[999]))
    assert response.status_code == 404
    assert response.json() == {"detail": "Monitor 999 not found."}


def test_non_numeric_id_is_404(api):
    assert api.get("/monitors/abc/").status_code == 404


# --- update / delete -----------------------------------------------------------


def test_patch_changes_only_the_sent_fields(api, monitor):
    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]), {"timeout_s": 9}, format="json"
    )

    assert response.status_code == 200
    monitor.refresh_from_db()
    assert monitor.timeout_s == 9
    assert monitor.name == "backend"  # untouched


def test_patch_to_a_taken_name_returns_409(api, monitor):
    other = create_monitor(name="other")
    response = api.patch(
        reverse("monitor-detail", args=[other.pk]), {"name": "backend"}, format="json"
    )
    assert response.status_code == 409


def test_patch_to_own_name_is_fine(api, monitor):
    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]), {"name": "backend"}, format="json"
    )
    assert response.status_code == 200


def test_delete_returns_204_then_404(api, monitor):
    url = reverse("monitor-detail", args=[monitor.pk])
    assert api.delete(url).status_code == 204
    assert api.delete(url).status_code == 404
    assert not Monitor.objects.filter(pk=monitor.pk).exists()
    assert Monitor.all_objects.filter(pk=monitor.pk).exists()


def test_a_deleted_monitor_is_gone_from_every_route_and_keeps_its_history(
    api, monitor, settings
):
    settings.PULSE_GRACE_DAYS = 3
    Check.objects.create(monitor=monitor, outcome="up", latency_ms=10)
    CheckHour.objects.create(
        monitor=monitor,
        hour=timezone.now().replace(minute=0, second=0, microsecond=0),
        checks=1,
        failures=0,
        latency_buckets={"16": 1},
    )
    ended = Incident.objects.create(
        monitor=monitor,
        resolved_at=timezone.now(),
        closed_reason=Incident.ClosedReason.RECOVERED,
    )
    Alert.objects.create(incident=ended, kind=Alert.Kind.RESOLVED)

    assert api.delete(f"/monitors/{monitor.pk}/").status_code == 204

    one = f"/monitors/{monitor.pk}/"
    for response in (
        api.get(one),
        api.patch(one, {"name": "renamed"}, format="json"),
        api.delete(one),
        api.get(one + "uptime/"),
        api.get(one + "breakdown/"),
        api.post(one + "incidents/", {}, format="json"),
        api.post(one + "check/"),
        api.put(one + "team/", {"team_id": None}, format="json"),
        api.delete(one + "contact/"),
    ):
        assert response.status_code == 404, response.request
    for query in ({}, {"team": "none"}, {"contact": "none"}):
        assert api.get("/monitors/", query).json()["count"] == 0
    kept = Monitor.all_objects.get(pk=monitor.pk)
    assert kept.next_check_at == NEVER_DUE
    assert kept.purge_after and kept.deleted_at
    assert kept.purge_after - kept.deleted_at == timedelta(days=3)
    assert (Check.objects.count(), CheckHour.objects.count()) == (1, 1)
    assert (Incident.objects.count(), Alert.objects.count()) == (1, 1)


def test_the_name_of_a_deleted_monitor_is_free_at_once(api, monitor):
    api.delete(f"/monitors/{monitor.pk}/")

    response = api.post("/monitors/", MONITOR_PAYLOAD, format="json")

    assert response.status_code == 201
    assert response.json()["name"] == monitor.name


def test_two_live_monitors_still_cannot_share_a_name(monitor):
    with pytest.raises(IntegrityError, match="uq_monitor_name"):
        create_monitor()


def test_deleted_at_and_purge_after_are_set_together(monitor):
    with pytest.raises(IntegrityError, match="ck_monitor_deleted"):
        Monitor.objects.filter(pk=monitor.pk).update(deleted_at=timezone.now())


# --- pagination ----------------------------------------------------------------


def test_list_is_paginated_with_a_total(api, db):
    for i in range(25):
        create_monitor(name=f"m{i:02d}")

    page1 = api.get(reverse("monitor-list")).json()
    assert page1["count"] == 25
    assert len(page1["results"]) == 20  # default limit
    assert "offset=20" in page1["next"]
    assert page1["previous"] is None

    page2 = api.get(reverse("monitor-list"), {"limit": 5, "offset": 20}).json()
    assert [m["name"] for m in page2["results"]] == ["m20", "m21", "m22", "m23", "m24"]
    assert page2["next"] is None


def test_list_limit_is_capped(api, db):
    for i in range(3):
        create_monitor(name=f"m{i}")
    response = api.get(reverse("monitor-list"), {"limit": 100000})
    assert len(response.json()["results"]) == 3  # fine: cap is 100, we have 3


# --- check now (its result and what it leaves alone: test_check_now.py) -----------


def test_check_now_on_unknown_monitor_is_404(api, fake_check):
    assert api.post(reverse("monitor-check", args=[999])).status_code == 404


def test_check_now_checks_that_monitor_and_no_other(api, monitor, fake_check):
    other = create_monitor(name="other")

    api.post(reverse("monitor-check", args=[other.pk]))

    assert fake_check.calls == [other]


# --- uptime (with a pinned clock) ----------------------------------------------


def test_uptime_counts_only_the_requested_window(api, monitor, settings):
    now = timezone.now()
    alive_from(monitor, now - timedelta(days=40))
    for days_ago, outcome, latency in [
        (1, "up", 100),
        (2, "degraded", 200),
        (3, "down", 300),  # inside 7 days
        (10, "down", 999),  # outside 7 days, inside 30
    ]:
        Check.objects.create(
            monitor=monitor,
            checked_at=now - timedelta(days=days_ago),
            outcome=outcome,
            status_code=503 if outcome == "down" else 200,
            latency_ms=latency,
            error_type="wrong_status" if outcome == "down" else None,
        )

    week = api.get(reverse("monitor-uptime", args=[monitor.pk]), {"days": 7}).json()
    assert week == {
        "days": 7,
        "uptime_percent": 66.67,  # 2 of 3: degraded is up
        "maintenance_percent": 0.0,
        "p95_latency_ms": 300,  # the 3rd of 3
        "checks": 3,
        "coverage_percent": 0.01,  # 3 checks of 40 s
        "unobserved_minutes": week["unobserved_minutes"],
        "checks_due": week["checks_due"],
        "completion_percent": 0.01,
    }
    assert 7 * 1440 - 2 <= week["unobserved_minutes"] < 7 * 1440 + 60 - 2
    assert 7 * 2880 <= week["checks_due"] <= 7 * 2880 + 120

    month = api.get(reverse("monitor-uptime", args=[monitor.pk]), {"days": 30}).json()
    assert month["checks"] == 4
    assert month["uptime_percent"] == 50.0


def test_uptime_counts_only_this_monitors_checks(api, monitor):
    other = create_monitor(name="other")
    now = timezone.now()
    alive_from(monitor, now - timedelta(days=1))
    for owner, outcome in [(monitor, "up"), (other, "down"), (other, "down")]:
        Check.objects.create(
            monitor=owner,
            checked_at=now - timedelta(seconds=5),
            outcome=outcome,
            status_code=200,
            latency_ms=1,
        )

    body = api.get(reverse("monitor-uptime", args=[monitor.pk])).json()
    assert body["checks"] == 1
    assert body["uptime_percent"] == 100.0


def test_uptime_with_no_checks_returns_nulls(api, monitor):
    body = api.get(reverse("monitor-uptime", args=[monitor.pk])).json()
    assert body == {
        "days": 7,
        "uptime_percent": None,
        "maintenance_percent": None,
        "p95_latency_ms": None,
        "checks": 0,
        "coverage_percent": None,
        "unobserved_minutes": 0.0,
        "checks_due": 1,  # at its creation, just now
        "completion_percent": 0.0,
    }


@pytest.mark.parametrize("days", ["5", "abc"])
def test_uptime_rejects_other_windows(api, monitor, days):
    response = api.get(reverse("monitor-uptime", args=[monitor.pk]), {"days": days})
    assert response.status_code == 400
    assert "days" in response.json()


# --- incidents -----------------------------------------------------------------


def test_second_open_incident_is_409_never_500(api, monitor):
    url = reverse("monitor-incidents", args=[monitor.pk])
    assert api.post(url, {"cause": "manual"}, format="json").status_code == 201
    response = api.post(url, {}, format="json")

    assert response.status_code == 409
    assert response.json() == {
        "detail": f"Monitor {monitor.pk} already has an open availability incident."
    }
    assert (
        Incident.objects.filter(monitor=monitor, resolved_at__isnull=True).count() == 1
    )


def test_incident_with_an_overlong_cause_is_400(api, monitor):
    url = reverse("monitor-incidents", args=[monitor.pk])
    response = api.post(url, {"cause": "x" * 256}, format="json")
    assert response.status_code == 400
    assert not Incident.objects.filter(monitor=monitor).exists()


def test_incident_can_reopen_after_being_resolved(api, monitor):
    url = reverse("monitor-incidents", args=[monitor.pk])
    first = api.post(url, {}, format="json").json()
    Incident.objects.filter(pk=first["id"]).update(resolved_at=timezone.now())

    assert api.post(url, {}, format="json").status_code == 201
    assert Incident.objects.filter(monitor=monitor).count() == 2


# --- maintenance windows -----------------------------------------------------------


def test_patch_puts_a_monitor_in_maintenance(api, monitor):
    until = timezone.now() + timedelta(hours=1)
    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"maintenance_until": until.isoformat()},
        format="json",
    )

    assert response.status_code == 200
    monitor.refresh_from_db()
    assert monitor.maintenance_until == until
    assert monitor.in_maintenance()


def test_maintenance_until_in_the_past_is_400(api, monitor):
    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"maintenance_until": (timezone.now() - timedelta(minutes=1)).isoformat()},
        format="json",
    )

    assert response.status_code == 400
    assert "maintenance_until" in response.json()


def test_null_ends_maintenance_now(api, monitor):
    Monitor.objects.filter(pk=monitor.pk).update(
        maintenance_until=timezone.now() + timedelta(hours=1)
    )
    response = api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"maintenance_until": None},
        format="json",
    )

    assert response.status_code == 200
    monitor.refresh_from_db()
    assert not monitor.in_maintenance()


def patch_maintenance(api, monitor, until):
    return api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"maintenance_until": None if until is None else until.isoformat()},
        format="json",
    )


def test_opening_a_window_records_when_it_started(api, monitor):
    before = timezone.now()

    patch_maintenance(api, monitor, timezone.now() + timedelta(hours=1))

    monitor.refresh_from_db()
    assert before <= monitor.maintenance_started_at <= timezone.now()


def test_moving_the_end_of_an_open_window_keeps_its_start(api, monitor):
    patch_maintenance(api, monitor, timezone.now() + timedelta(hours=1))
    monitor.refresh_from_db()
    started = monitor.maintenance_started_at

    patch_maintenance(api, monitor, timezone.now() + timedelta(hours=3))
    patch_maintenance(api, monitor, timezone.now() + timedelta(minutes=30))

    monitor.refresh_from_db()
    assert monitor.maintenance_started_at == started


def test_a_window_after_one_that_ended_starts_again(api, monitor):
    long_ago = timezone.now() - timedelta(days=2)
    Monitor.objects.filter(pk=monitor.pk).update(
        maintenance_started_at=long_ago,
        maintenance_until=long_ago + timedelta(hours=1),
    )

    patch_maintenance(api, monitor, timezone.now() + timedelta(hours=1))

    monitor.refresh_from_db()
    assert monitor.maintenance_started_at > long_ago + timedelta(days=1)


def test_moving_the_end_of_a_window_with_no_stored_start_starts_it(api, monitor):
    """Only a writer that skips the services opens such a window."""
    Monitor.objects.filter(pk=monitor.pk).update(
        maintenance_until=timezone.now() + timedelta(hours=1)
    )
    before = timezone.now()

    patch_maintenance(api, monitor, timezone.now() + timedelta(hours=2))

    monitor.refresh_from_db()
    assert monitor.maintenance_started_at >= before


def test_ending_a_window_keeps_when_it_started(api, monitor):
    patch_maintenance(api, monitor, timezone.now() + timedelta(hours=1))
    monitor.refresh_from_db()
    started = monitor.maintenance_started_at

    patch_maintenance(api, monitor, None)

    monitor.refresh_from_db()
    assert (monitor.maintenance_until, monitor.maintenance_started_at) == (
        None,
        started,
    )


def test_a_monitor_created_in_maintenance_starts_its_window(api):
    body = {
        **MONITOR_PAYLOAD,
        "maintenance_until": (timezone.now() + timedelta(hours=1)).isoformat(),
    }

    created = api.post(reverse("monitor-list"), body, format="json").json()

    started = Monitor.objects.get(pk=created["id"]).maintenance_started_at
    assert started is not None
    assert created["maintenance_started_at"] == started.isoformat().replace(
        "+00:00", "Z"
    )


def test_the_start_of_a_window_cannot_be_written(api, monitor):
    api.patch(
        reverse("monitor-detail", args=[monitor.pk]),
        {"maintenance_started_at": "2001-01-01T00:00:00Z"},
        format="json",
    )

    monitor.refresh_from_db()
    assert monitor.maintenance_started_at is None
