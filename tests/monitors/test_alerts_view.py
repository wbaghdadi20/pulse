"""GET /t/<slug>/monitors/<id>/alerts/: a monitor's alerts, newest first, each with
whether it was routed and what became of each delivery. Every member and key that
reads the monitor reads it; it names destinations, never where they point."""

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from core import mail
from monitors import alerting, incident_rules
from monitors.models import Alert, Incident, Monitor
from notifications import resend
from notifications.models import Destination, Notification
from orgs.models import Membership
from orgs.policy import Actor, SecondFactor
from tests.conftest import (
    client_with_key,
    create_api_key,
    create_monitor,
    create_route,
)
from tests.notifications import conftest as deliveries
from tests.notifications.conftest import START, webhook
from tests.notifications.test_channels import (
    SLACK_HOST,
    email_destination,
    slack_destination,
)
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

clock = deliveries.clock
receiver = deliveries.receiver
send = deliveries.send
mail_on = deliveries.mail_on

HOST = "hooks.acme.test"


def incident_of(monitor: Monitor, cause: str = "timeout") -> Incident:
    """Resolved, so that a monitor may have several."""
    return Incident.objects.create(
        monitor=monitor, cause=cause, opened_at=START, resolved_at=START
    )


def opened(incident: Incident) -> Alert:
    alert = alerting.queue_alert(incident, Alert.Kind.OPENED)
    assert alert is not None
    return alert


def alerts(client, monitor: Monitor, **query: Any) -> dict[str, Any]:
    response = client.get(f"/monitors/{monitor.pk}/alerts/", query)
    assert response.status_code == 200, response.content
    answer: dict[str, Any] = response.json()
    return answer


def test_an_alert_routed_to_a_webhook_shows_its_delivery(
    api, monitor, receiver, clock, send
):
    webhook("On-call", HOST)
    alert = opened(incident_of(monitor))
    assert alert.notification is not None
    (delivery,) = alert.notification.deliveries.all()
    send(delivery)

    (item,) = alerts(api, monitor)["results"]

    assert item == {
        "id": alert.pk,
        "incident_id": alert.incident_id,
        "kind": "opened",
        "created_at": item["created_at"],
        "routed": True,
        "routing_reason": None,
        "fallback_used": False,
        "fallback": None,
        "deliveries": [
            {
                "id": delivery.pk,
                "destination": {"name": "On-call", "layer": "organization"},
                "status": "sent",
                "reason": "",
                "attempts": 1,
                "last_status_code": 200,
                "last_error": "",
                "sent_at": "2026-12-14T10:00:00Z",
                "confirmed_by": "receiver",
                "next_attempt_at": None,
            }
        ],
    }


def test_an_alert_with_no_destination_was_not_routed(api, monitor, clock):
    opened(incident_of(monitor))

    (item,) = alerts(api, monitor)["results"]

    assert (item["routed"], item["deliveries"]) == (False, [])


def test_an_alert_from_before_deliveries_says_nothing_of_routing(api, monitor):
    Alert.objects.create(incident=incident_of(monitor), kind=Alert.Kind.OPENED)

    (item,) = alerts(api, monitor)["results"]

    assert (item["routed"], item["deliveries"]) == (None, [])


def test_from_the_api_alone_an_admin_answers_every_question_about_an_alert(
    monitor, receiver, clock, send
):
    """Routed? To whom? Accepted? By whom? When? Why not? Tried again? A fallback?"""
    admin = client_of(person("admin@acme.test", Membership.Role.ADMIN))
    webhook("On-call", HOST)
    slack_destination("#ops")
    receiver.answer(SLACK_HOST, httpx.Response(503))
    alert = opened(incident_of(monitor))
    assert alert.notification is not None
    for delivery in alert.notification.deliveries.all():
        send(delivery)

    (item,) = alerts(admin, monitor)["results"]
    told = {d["destination"]["name"]: d for d in item["deliveries"]}

    assert item["routed"] is True
    assert set(told) == {"On-call", "#ops"}
    assert (told["On-call"]["status"], told["#ops"]["status"]) == ("sent", "pending")
    assert told["On-call"]["confirmed_by"] == "receiver"
    assert told["On-call"]["sent_at"] == "2026-12-14T10:00:00Z"
    assert (told["#ops"]["last_status_code"], told["#ops"]["last_error"]) == (
        503,
        "503",
    )
    assert told["#ops"]["next_attempt_at"] is not None
    assert (item["fallback_used"], item["fallback"]) == (False, None)


@pytest.fixture
def refused_opening(monitor, receiver, clock, send) -> Callable[[], Notification]:
    """An incident's opening, refused for good by the only destination it had."""

    def begin() -> Notification:
        webhook("On-call", HOST)
        receiver.answer(HOST, httpx.Response(410))
        incident = incident_rules.open_incident_for(
            monitor, "timeout", opened_at=clock()
        )
        opening = Alert.objects.get(incident=incident).notification
        assert opening is not None
        send(opening.deliveries.get())
        return opening

    return begin


def backed_up() -> None:
    create_route(webhook("backup", "b.test", routed=False), is_fallback=True)


def fell_back(api, monitor: Monitor) -> tuple[bool, str | None]:
    opening = alerts(api, monitor)["results"][-1]
    assert opening["kind"] == "opened"
    return opening["fallback_used"], opening["fallback"]


@pytest.mark.parametrize(
    ("answer", "says"),
    [(httpx.Response(200), "sent"), (httpx.Response(410), "not_sent")],
)
def test_a_fallback_is_pending_until_its_destination_answers(
    api, monitor, receiver, send, refused_opening, answer, says
):
    backed_up()
    receiver.answer("b.test", answer)
    opening = refused_opening()
    assert fell_back(api, monitor) == (True, "pending")

    send(opening.deliveries.get(fallback=True))

    assert fell_back(api, monitor) == (True, says)


def test_one_of_several_backups_that_accepts_it_is_enough(
    api, monitor, receiver, send, refused_opening
):
    backed_up()
    create_route(webhook("second", "c.test", routed=False), is_fallback=True)
    receiver.answer("b.test", httpx.Response(410))
    first, second = refused_opening().deliveries.filter(fallback=True).order_by("pk")

    send(first)
    assert fell_back(api, monitor) == (True, "pending")
    send(second)

    assert fell_back(api, monitor) == (True, "sent")


def test_a_backup_sent_again_by_hand_is_pending_then_sent(
    api, monitor, receiver, send, refused_opening
):
    backed_up()
    receiver.answer("b.test", httpx.Response(410), httpx.Response(200))
    backup = refused_opening().deliveries.get(fallback=True)
    send(backup)
    assert fell_back(api, monitor) == (True, "not_sent")

    admin = Actor.of(person("resender@example.com"), SecondFactor.PROVEN)
    resend.retry_delivery(admin, backup.pk)
    assert fell_back(api, monitor) == (True, "pending")
    send(backup)

    assert fell_back(api, monitor) == (True, "sent")


def test_an_ending_says_what_became_of_its_own_fallback_deliveries(
    api, monitor, send, refused_opening
):
    backed_up()
    opening = refused_opening()
    send(opening.deliveries.get(fallback=True))
    incident_rules.resolve_incident(Incident.objects.get())

    ending, opened_one = alerts(api, monitor)["results"]

    assert (ending["fallback_used"], ending["fallback"]) == (True, "pending")
    assert (ending["routed"], ending["routing_reason"]) == (True, None)
    assert opened_one["fallback"] == "sent"


def test_without_a_backup_it_says_why_and_the_ending_says_nothing(
    api, monitor, refused_opening
):
    refused_opening()
    incident_rules.resolve_incident(Incident.objects.get())

    ending, opened_one = alerts(api, monitor)["results"]

    assert (opened_one["fallback_used"], opened_one["fallback"]) == (
        False,
        "no_matching_route",
    )
    assert (ending["fallback_used"], ending["fallback"]) == (False, None)


def test_an_opening_too_old_for_its_fallback_says_so_whatever_the_limit_becomes(
    api, monitor, receiver, clock, send, settings
):
    webhook("On-call", HOST)
    backed_up()
    incident = incident_rules.open_incident_for(monitor, "timeout", opened_at=clock())
    opening = Alert.objects.get(incident=incident)
    assert opening.notification is not None
    clock.advance(hours=settings.PULSE_DELIVERY_MAX_AGE_HOURS)

    send(opening.notification.deliveries.get())

    assert fell_back(api, monitor) == (False, "too_old")
    settings.PULSE_DELIVERY_MAX_AGE_HOURS *= 2
    assert fell_back(api, monitor) == (False, "too_old")


def test_a_fallback_that_expired_untried_was_not_sent_whatever_the_limit_becomes(
    api, monitor, clock, send, settings, refused_opening
):
    backed_up()
    backup = refused_opening().deliveries.get(fallback=True)
    clock.advance(hours=settings.PULSE_DELIVERY_MAX_AGE_HOURS)

    send(backup)

    assert backup.status == "expired"
    assert fell_back(api, monitor) == (True, "not_sent")
    settings.PULSE_DELIVERY_MAX_AGE_HOURS *= 2
    assert fell_back(api, monitor) == (True, "not_sent")


@pytest.mark.parametrize("why", ["destination_inactive", "monitor_deleted"])
def test_a_fallback_skipped_before_it_was_tried_was_not_sent(
    api, monitor, refused_opening, why
):
    backed_up()
    refused_opening().deliveries.filter(fallback=True).update(
        status="skipped", reason=why
    )

    assert fell_back(api, monitor) == (True, "not_sent")


@pytest.mark.parametrize("backup_works", [True, False])
def test_an_opening_whose_destination_is_off_says_why_and_who_was_told(
    api, monitor, clock, published, backup_works
):
    general = webhook("On-call", HOST)
    backed_up()
    off = [general.name] if backup_works else [general.name, "backup"]
    Destination.objects.filter(name__in=off).update(status="inactive")

    incident_rules.open_incident_for(monitor, "timeout", opened_at=clock())

    (item,) = alerts(api, monitor)["results"]
    assert (item["routed"], item["routing_reason"]) == (
        backup_works,
        "destination_not_usable",
    )
    assert fell_back(api, monitor) == (
        (True, "pending") if backup_works else (False, "destination_not_usable")
    )


def test_an_alert_only_the_contact_hears_of_is_not_routed(api, monitor, published):
    own = Destination.objects.create(
        scope="personal",
        membership_id=monitor.contact_id,
        name="own",
        type="email",
        config={"to": "own@mail.test"},
    )
    create_route(own, "personal")

    incident_rules.open_incident_for(monitor, "timeout")

    (item,) = alerts(api, monitor)["results"]
    assert (item["routed"], item["routing_reason"]) == (False, "no_matching_route")
    assert len(item["deliveries"]) == 1


def test_alerts_come_newest_first_in_pages(api, monitor, clock):
    made = [opened(incident_of(monitor, f"cause {n}")).pk for n in range(3)]

    first = alerts(api, monitor, limit=2)
    second = api.get(first["next"]).json()

    assert [a["id"] for a in first["results"] + second["results"]] == made[::-1]
    assert second["next"] is None


def test_another_monitors_alerts_are_not_listed(api, monitor, clock):
    other = create_monitor(name="other")
    opened(incident_of(other))

    assert alerts(api, monitor)["results"] == []


def test_a_member_and_a_key_read_it_and_see_names_only(monitor, clock):
    webhook("On-call", HOST)
    opened(incident_of(monitor))
    member = client_of(person("member@acme.test", Membership.Role.MEMBER))
    _, secret = create_api_key("member")

    for client in (member, client_with_key(secret)):
        (item,) = alerts(client, monitor)["results"]
        (delivery,) = item["deliveries"]
        assert set(delivery["destination"]) == {"name", "layer"}
        assert HOST not in str(item)


def test_a_mail_refused_for_good_shows_only_its_code(
    api, monitor, clock, send, mail_on, monkeypatch
):
    """The relay's words can name the mailbox: they stay in the owner's and admins'
    log."""

    def refused(*args: Any, **kwargs: Any) -> None:
        raise mail.MailRefused(
            550, "Recipient oncall not found by SMTP address lookup", permanent=True
        )

    monkeypatch.setattr(mail, "send", refused)
    email_destination("oncall@acme.test")
    alert = opened(incident_of(monitor))
    assert alert.notification is not None
    (delivery,) = alert.notification.deliveries.all()
    send(delivery)
    member = client_of(person("member@acme.test", Membership.Role.MEMBER))

    for client in (member, api):
        (item,) = alerts(client, monitor)["results"]
        (shown,) = item["deliveries"]
        assert (shown["reason"], shown["last_error"]) == ("email_rejected", "550")
        assert "oncall" not in str(item)
    logged = api.get(f"/deliveries/{delivery.pk}/").json()
    assert logged["last_error"].startswith("550 Recipient")


def test_a_deleted_monitor_is_404(api, monitor):
    Monitor.objects.filter(pk=monitor.pk).update(
        deleted_at=timezone.now(), purge_after=timezone.now()
    )

    response = api.get(f"/monitors/{monitor.pk}/alerts/")

    assert response.status_code == 404


def test_another_organizations_monitor_is_404(api, acme, globex):
    with globex:
        theirs = create_monitor(contact=None, name="theirs")

    assert api.get(f"/monitors/{theirs.pk}/alerts/").status_code == 404


def queries(client, monitor: Monitor) -> int:
    with CaptureQueriesContext(connection) as read:
        alerts(client, monitor, limit=100)
    return len(read.captured_queries)


def test_thirty_alerts_read_as_many_queries_as_one(api, monitor, clock):
    """Every query is counted: a destination or notification read per row would
    show here."""
    webhook("On-call", HOST)
    slack_destination("#ops")
    opened(incident_of(monitor, "cause 0"))
    one = queries(api, monitor)
    for n in range(1, 30):
        opened(incident_of(monitor, f"cause {n}"))

    assert len(alerts(api, monitor, limit=100)["results"]) == 30
    assert queries(api, monitor) == one
