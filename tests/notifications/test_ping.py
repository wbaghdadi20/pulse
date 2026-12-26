"""Testing a destination: POST /t/<slug>/destinations/<id>/ping/ queues one attempt
that `ping_destination` makes in the worker, through the type's own sending, and
writes on the destination. Creating a destination pings it once. The receiver is the
fake one of conftest.py; the ping's task is run in place from what was published."""

import hashlib
import hmac
import json
import logging
import uuid
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from django.core import mail as django_mail
from redis.exceptions import ConnectionError as RedisConnectionError

from accounts.models import User
from config.celery import app
from core import mail as core_mail
from core import ratelimit
from core.models import OutgoingMail
from monitors.models import AlertRoute
from notifications import deliveries, ping, tasks
from notifications.models import Delivery, Destination, DestinationStatus
from notifications.secrets import credentials_of
from orgs.models import Membership, Organization
from tests.conftest import (
    as_the_worker,
    client_for,
    client_with_key,
    create_api_key,
    membership_of,
)
from tests.notifications.conftest import webhook
from tests.notifications.test_channels import (
    SLACK_HOST,
    email_destination,
    slack_destination,
)
from tests.notifications.test_destinations import client_of, person

pytestmark = pytest.mark.django_db

HOST = "hooks.acme.example"
PING = "notifications.tasks.ping_destination"


@pytest.fixture
def hook(acme) -> Destination:
    return webhook("On-call", HOST)


@pytest.fixture
def pinned(monkeypatch) -> list[float]:
    """The ping counters' clock: [seconds]; move it by assigning."""
    now = [datetime(2026, 12, 14, 10, 0, 5, tzinfo=UTC).timestamp()]
    monkeypatch.setattr(ping, "counts_clock", lambda: now[0])
    return now


def pings(published) -> list[tuple[Any, ...]]:
    return [p.args for p in published if p.task == PING]


def run_pings(published) -> None:
    for args in pings(published):
        tasks.ping_destination(*args)
    published.clear()


def read(api, destination: Destination) -> dict[str, Any]:
    answer: dict[str, Any] = api.get(f"/destinations/{destination.pk}/").json()
    return answer


# --- on request ----------------------------------------------------------------------


def test_a_webhook_ping_is_signed_and_names_its_organization_and_destination(
    api, acme, hook, receiver, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        response = api.post(f"/destinations/{hook.pk}/ping/")
    assert (response.status_code, response.content) == (202, b"")
    assert response["Cache-Control"] == "no-store"
    ((destination_id, ping_id),) = pings(published)
    run_pings(published)

    (request,) = receiver.to(HOST)
    body = json.loads(request.content)
    assert body == {
        "version": 1,
        "event": "ping",
        "delivery_id": ping_id,
        "organization_id": str(acme.public_id),
        "organization": "acme",
        "destination_id": hook.pk,
        "routed": True,
        "sent_at": body["sent_at"],
    }
    assert request.headers["webhook-id"] == ping_id
    credentials = credentials_of(hook)
    assert credentials is not None
    secret = credentials["secret"]
    expected = hmac.new(secret.encode(), request.content, hashlib.sha256).hexdigest()
    assert request.headers["X-Pulse-Signature"] == expected
    assert destination_id == hook.pk
    assert Delivery.objects.count() == 0


def test_each_ping_has_an_id_of_its_own(
    api, hook, receiver, published, pinned, django_capture_on_commit_callbacks
):
    for minute in range(2):
        pinned[0] += 60 * minute
        with django_capture_on_commit_callbacks(execute=True):
            assert api.post(f"/destinations/{hook.pk}/ping/").status_code == 202
        run_pings(published)

    first, second = receiver.to(HOST)
    assert first.headers["webhook-id"] != second.headers["webhook-id"]


def test_the_result_is_on_the_destination(
    api, hook, receiver, published, django_capture_on_commit_callbacks
):
    assert read(api, hook)["last_ping"] is None
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{hook.pk}/ping/")
    run_pings(published)

    shown = read(api, hook)

    assert shown["last_ping"] == {
        "at": shown["last_ping"]["at"],
        "status_code": 200,
        "duration_ms": shown["last_ping"]["duration_ms"],
        "error": "",
        "confirmed_by": "receiver",
    }
    assert shown["last_ping"]["at"] is not None
    assert shown["health"]["state"] == "working"


def test_a_refused_ping_says_why_and_the_destination_fails(
    api, hook, receiver, published, django_capture_on_commit_callbacks
):
    receiver.answer(HOST, httpx.Response(410))
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{hook.pk}/ping/")
    run_pings(published)

    shown = read(api, hook)

    assert (shown["last_ping"]["status_code"], shown["last_ping"]["error"]) == (
        410,
        "410",
    )
    assert shown["last_ping"]["confirmed_by"] is None
    assert (shown["health"]["state"], shown["health"]["reason"]) == (
        "failing",
        "receiver_refused",
    )


def test_a_slack_ping_is_a_test_line_naming_the_destination(
    api, acme, receiver, published, django_capture_on_commit_callbacks
):
    slack = slack_destination("#ops <!channel>")
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{slack.pk}/ping/")
    run_pings(published)

    (request,) = receiver.to(SLACK_HOST)
    assert json.loads(request.content) == {
        "text": "Pulse test for destination #ops &lt;!channel&gt;"
    }
    assert read(api, slack)["last_ping"]["confirmed_by"] == "receiver"


def test_an_email_ping_is_a_test_mail_counted_and_accepted_by_the_relay(
    api, acme, mail_on, published, django_capture_on_commit_callbacks
):
    mailbox = email_destination("oncall@acme.test")
    Destination.objects.filter(pk=mailbox.pk).update(name="Ops\nmail")
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{mailbox.pk}/ping/")
    run_pings(published)

    (sent,) = django_mail.outbox
    assert sent.to == ["oncall@acme.test"]
    assert sent.subject == "[Pulse] test for destination Ops mail"
    assert OutgoingMail.objects.filter(kind="alert").count() == 1
    assert read(api, mailbox)["last_ping"]["confirmed_by"] == "relay"


def unrouted(destination: Destination) -> Destination:
    AlertRoute.objects.filter(destination=destination).delete()
    return destination


def pinged(destination: Destination) -> None:
    acme = Organization.objects.get(slug="acme")
    ping.run_ping(acme, destination.pk, uuid.uuid4())


def test_a_test_of_a_destination_no_route_names_says_so_and_what_to_do(
    acme, hook, mail_on, receiver
):
    slack = slack_destination("#ops")
    mailbox = email_destination("oncall@acme.test")
    for destination in (hook, slack, mailbox):
        pinged(unrouted(destination))

    (to_hook,), (to_slack,) = receiver.to(HOST), receiver.to(SLACK_HOST)
    assert json.loads(to_hook.content)["routed"] is False
    assert json.loads(to_slack.content)["text"] == (
        "Pulse test for destination #ops. It gets no alert yet: no enabled route "
        "names it. "
        "An owner or admin adds one with POST /t/acme/routes/ and "
        f'"destination_id": {slack.pk}.'
    )
    (sent,) = django_mail.outbox
    assert sent.body.strip() == (
        f"Pulse test for destination {mailbox.name}. It gets no alert yet: no enabled "
        "route names it. An owner or admin adds one with POST /t/acme/routes/ and "
        f'"destination_id": {mailbox.pk}.\n\n'
        "If you read this, mail from Pulse reaches this address."
    )


def test_a_routed_mailbox_is_told_it_gets_what_its_routes_send(acme, mail_on):
    mailbox = email_destination("oncall@acme.test")

    pinged(mailbox)

    (sent,) = django_mail.outbox
    assert sent.body.strip() == (
        f"Pulse test for destination {mailbox.name}.\n\n"
        "If you read this, mail from Pulse reaches this address. It gets the alerts "
        "that the routes of acme send it. Nothing needs to be done."
    )


def test_a_test_says_what_is_true_when_it_is_sent(
    api, hook, receiver, published, django_capture_on_commit_callbacks
):
    """Asked for before the route is switched off, sent after."""
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{hook.pk}/ping/")
    AlertRoute.objects.filter(destination=hook).update(enabled=False)

    run_pings(published)

    (request,) = receiver.to(HOST)
    assert json.loads(request.content)["routed"] is False


def test_a_mail_refused_for_good_shows_its_reply_code_only(
    api, acme, mail_on, published, monkeypatch, django_capture_on_commit_callbacks
):
    def refused(*args: Any, **kwargs: Any) -> None:
        raise core_mail.MailRefused(
            550, "Recipient oncall not found by SMTP address lookup", permanent=True
        )

    monkeypatch.setattr(core_mail, "send", refused)
    mailbox = email_destination("oncall@acme.test")
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{mailbox.pk}/ping/")
    run_pings(published)

    shown = read(api, mailbox)

    assert (shown["last_ping"]["status_code"], shown["last_ping"]["error"]) == (
        550,
        "550",
    )
    assert shown["health"]["reason"] == "email_rejected"


def test_a_ping_to_a_blocked_address_sends_nothing(
    api, hook, receiver, published, dns, django_capture_on_commit_callbacks
):
    dns[HOST] = ["10.0.0.1"]
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{hook.pk}/ping/")
    run_pings(published)

    assert receiver.requests == []
    shown = read(api, hook)
    assert shown["last_ping"]["error"] == "blocked_address"
    assert shown["health"]["reason"] == "blocked_address"


def test_a_destination_deleted_before_its_ping_runs_is_left_alone(
    api, hook, receiver, published, django_capture_on_commit_callbacks, caplog
):
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{hook.pk}/ping/")
    Destination.objects.filter(pk=hook.pk).update(
        deleted_at=datetime(2026, 12, 14, tzinfo=UTC),
        purge_after=datetime(2026, 12, 21, tzinfo=UTC),
    )
    caplog.set_level(logging.INFO)

    run_pings(published)

    assert receiver.requests == []
    hook.refresh_from_db()
    assert hook.last_ping_at is None
    assert "destination_ping_skipped" in caplog.text


def test_a_failed_publish_is_logged_and_the_ping_still_answers_202(
    api, hook, monkeypatch, caplog, django_capture_on_commit_callbacks
):
    def broken(*args: Any, **kwargs: Any) -> None:
        raise ConnectionError("broker down")

    monkeypatch.setattr(tasks.ping_destination, "apply_async", broken)
    with django_capture_on_commit_callbacks(execute=True):
        response = api.post(f"/destinations/{hook.pk}/ping/")

    assert response.status_code == 202
    assert "destination_ping_publish_failed" in caplog.text


# --- refusals and limits -------------------------------------------------------------


def test_an_inactive_destination_is_not_pinged(api, hook, published):
    Destination.objects.filter(pk=hook.pk).update(status=DestinationStatus.INACTIVE)

    response = api.post(f"/destinations/{hook.pk}/ping/")

    assert response.status_code == 409
    assert response.json() == {
        "detail": f"Destination {hook.pk} is inactive. Switch it on to test it.",
        "code": "destination_inactive",
    }
    assert pings(published) == []


def test_a_deleted_or_unknown_destination_is_404(api, acme, published):
    gone = webhook("Gone", "gone.example", deleted=True)

    assert api.post(f"/destinations/{gone.pk}/ping/").status_code == 404
    assert api.post("/destinations/999999/ping/").status_code == 404
    assert pings(published) == []


def test_a_second_ping_in_the_minute_waits(
    api, hook, published, pinned, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        assert api.post(f"/destinations/{hook.pk}/ping/").status_code == 202
        refused = api.post(f"/destinations/{hook.pk}/ping/")

    assert refused.status_code == 429
    assert refused.json() == {
        "detail": "Request was throttled. Expected available in 55 seconds.",
        "limit": "destination_pings_per_minute",
    }
    assert refused["Retry-After"] == "55"
    assert len(pings(published)) == 1


def test_the_eleventh_ping_in_the_hour_waits_for_the_next(api, hook, published, pinned):
    for _ in range(10):
        assert api.post(f"/destinations/{hook.pk}/ping/").status_code == 202
        pinned[0] += 60

    refused = api.post(f"/destinations/{hook.pk}/ping/")

    assert refused.status_code == 429
    assert refused.json()["limit"] == "destination_pings_per_hour"


def test_counts_are_per_destination_and_per_organization(
    api, acme, globex, hook, pinned
):
    """globex's destination has acme's destination's id: each is counted apart."""
    other = webhook("Other", "other.example")
    assert api.post(f"/destinations/{hook.pk}/ping/").status_code == 202
    assert api.post(f"/destinations/{other.pk}/ping/").status_code == 202
    with globex:
        theirs = webhook("Theirs", "theirs.example", routed=False)
        Destination.objects.filter(pk=theirs.pk).update(id=hook.pk)
    admin = User.objects.create_user("admin@globex.test")
    membership_of(admin, globex, role=Membership.Role.ADMIN)

    response = client_for(admin, "globex").post(f"/destinations/{hook.pk}/ping/")

    assert response.status_code == 202


def test_without_redis_a_ping_is_refused_with_503(api, hook, monkeypatch, published):
    def down(*args: Any, **kwargs: Any) -> Any:
        raise RedisConnectionError("down")

    monkeypatch.setattr(ratelimit, "fixed_window", down)

    response = api.post(f"/destinations/{hook.pk}/ping/")

    assert response.status_code == 503
    assert response["Retry-After"] == "5"
    assert pings(published) == []


def test_a_member_and_a_key_are_refused(acme, hook):
    member = client_of(person("member@acme.test", Membership.Role.MEMBER))
    _, secret = create_api_key("admin")

    assert member.post(f"/destinations/{hook.pk}/ping/").status_code == 403
    refused = client_with_key(secret).post(f"/destinations/{hook.pk}/ping/")
    assert refused.json()["code"] == "key_not_allowed"


# --- at creation ---------------------------------------------------------------------


def test_a_new_destination_is_pinged_once_uncounted(
    api, acme, receiver, published, pinned, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        made = api.post(
            "/destinations/",
            {"name": "New", "type": "webhook", "url": "https://new.example/hook"},
            format="json",
        ).json()
    assert len(pings(published)) == 1
    run_pings(published)

    shown = api.get(f"/destinations/{made['id']}/").json()
    assert shown["last_ping"]["status_code"] == 200
    with django_capture_on_commit_callbacks(execute=True):
        assert api.post(f"/destinations/{made['id']}/ping/").status_code == 202


def test_a_failing_first_ping_leaves_the_destination_and_no_delivery(
    api, acme, receiver, published, django_capture_on_commit_callbacks
):
    receiver.answer("new.example", httpx.Response(500))
    with django_capture_on_commit_callbacks(execute=True):
        made = api.post(
            "/destinations/",
            {"name": "New", "type": "webhook", "url": "https://new.example/hook"},
            format="json",
        ).json()
    run_pings(published)

    shown = api.get(f"/destinations/{made['id']}/").json()
    assert shown["last_ping"]["status_code"] == 500
    assert shown["health"] == {
        "state": "failing",
        "since": shown["health"]["since"],
        "observed_at": shown["health"]["since"],
        "reason": "500",
    }
    assert Delivery.objects.count() == 0


# --- what is never written -----------------------------------------------------------


def test_no_log_line_or_answer_holds_the_url_or_its_secret(
    api, hook, receiver, published, caplog, django_capture_on_commit_callbacks
):
    caplog.set_level(logging.DEBUG)
    receiver.answer(HOST, httpx.Response(500, text="t0ken s3cret"))
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{hook.pk}/ping/")
    run_pings(published)

    shown = json.dumps(read(api, hook))
    logged = [r.getMessage() for r in caplog.records] + [
        json.dumps({k: str(v) for k, v in vars(r).items()}) for r in caplog.records
    ]
    for text in [shown, *logged]:
        for secret in ("t0ken", "s3cret", "whsec_test", "/hook/"):
            assert secret not in text, text
    (line,) = [
        r for r in caplog.records if r.getMessage().startswith("destination_ping:")
    ]
    assert (line.destination_id, line.outcome, line.status_code) == (
        hook.pk,
        "rejected",
        500,
    )
    assert uuid.UUID(line.ping_id)


# --- in the worker -------------------------------------------------------------------


def test_a_ping_is_queued_from_its_organization_on_the_deliveries_queue(
    api, acme, hook, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        api.post(f"/destinations/{hook.pk}/ping/")

    (message,) = [p for p in published if p.task == PING]
    assert message.schema == acme.schema_name
    assert message.options["time_limit"] == deliveries.attempt_time_limit_s("webhook")
    assert app.amqp.router.route({}, PING)["queue"].name == "deliveries"


def test_run_as_the_worker_in_globex_it_pings_globexs_only(
    acme, globex, hook, receiver
):
    with globex:
        theirs = webhook("Theirs", "globex.example", routed=False)
        Destination.objects.filter(pk=theirs.pk).update(id=hook.pk + 500)
        theirs_pk = hook.pk + 500

    as_the_worker(
        tasks.ping_destination, globex.schema_name, theirs_pk, str(uuid.uuid4())
    )

    assert [r.headers["Host"] for r in receiver.requests] == ["globex.example"]
    hook.refresh_from_db()
    assert hook.last_ping_at is None
    with globex:
        assert Destination.objects.get(pk=theirs_pk).last_ping_at is not None
