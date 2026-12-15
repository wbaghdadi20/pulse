"""Slack and email destinations through `send_delivery`: what each receives, and
which answers end a delivery. The machine itself (order, pacing, retry window):
test_deliveries.py."""

import json
from datetime import timedelta

import httpx
import pytest
from django.core import mail as django_mail

from core import mail, pipeline
from core.db import database_clock
from core.models import OutgoingMail
from notifications import deliveries, services
from notifications.models import (
    AttemptOutcome,
    Delivery,
    DeliveryAttempt,
    DeliveryStatus,
    Destination,
    DestinationType,
    Notification,
    Reason,
    Scope,
)
from notifications.secrets import seal_credentials
from notifications.strategies import fingerprint
from tests.core import test_mail_smtp
from tests.notifications.conftest import START, due, notify

pytestmark = pytest.mark.django_db

relay = test_mail_smtp.relay  # a scripted relay on a local port

SLACK_HOST = "hooks.slack.com"
SLACK_URL = "https://hooks.slack.com/services/T0ACME/B0OPS/s3cretToken"
TO = "oncall@acme.test"


def slack_destination(name: str = "#ops", url: str = SLACK_URL) -> Destination:
    destination = Destination(
        scope=Scope.ORGANIZATION,
        name=name,
        type=DestinationType.SLACK,
        config={
            "url": "https://hooks.slack.com/services/T0ACME/B0OPS/…",
            "url_fingerprint": fingerprint(url),
        },
    )
    seal_credentials(destination, {"url": url})
    destination.save()
    return destination


def email_destination(to: str = TO) -> Destination:
    return Destination.objects.create(
        scope=Scope.ORGANIZATION,
        name="Ops mail",
        type=DestinationType.EMAIL,
        config={"to": to},
    )


@pytest.fixture
def slack(acme):
    return slack_destination()


@pytest.fixture
def mailbox(acme, mail_on):
    return email_destination()


def only(notification: Notification) -> Delivery:
    (delivery,) = notification.deliveries.all()
    return delivery


def attempts_of(delivery: Delivery) -> list[DeliveryAttempt]:
    return list(DeliveryAttempt.objects.filter(delivery=delivery).order_by("number"))


def worded(destinations: list[Destination], **fields):
    return notify(
        destinations,
        payload={
            "body": {"report": 7},
            "line": "Report 7 is ready.",
            "subject": "[Pulse] acme: report 7",
            "text": "Report 7 is ready.\nIt covers the week.",
        },
        **fields,
    )


def opened_and_ended(destination: Destination) -> tuple[Delivery, Delivery]:
    opened = services.notify(
        kind="job.started",
        payload={"subject": "down", "text": "It is down.", "line": "down"},
        destination_ids=[destination.pk],
        dedup_key="alert:1",
        ordering_key="incident:1",
        sequence=1,
        closes=False,
        occurred_at=START,
    )
    ended = services.notify_ending(
        kind="job.finished",
        payload={"subject": "up", "text": "It is up.", "line": "up"},
        dedup_key="alert:2",
        ordering_key="incident:1",
        sequence=2,
        occurred_at=START,
    )
    return only(opened), only(ended)


# --- Slack ---------------------------------------------------------------------------


def test_slack_gets_the_line_as_text_only_at_its_url(slack, receiver, clock, send):
    delivery = only(worded([slack]))

    send(delivery)

    (request,) = receiver.to(SLACK_HOST)
    assert str(request.url).endswith("/services/T0ACME/B0OPS/s3cretToken")
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == {"text": "Report 7 is ready."}
    assert "X-Pulse-Signature" not in request.headers
    assert delivery.status == DeliveryStatus.SENT


def test_slack_gets_the_line_escaped_so_it_mentions_and_links_nothing(
    slack, receiver, clock, send
):
    delivery = only(
        notify([slack], payload={"line": "<!channel> shop & <https://x.test|y>"})
    )

    send(delivery)

    (request,) = receiver.to(SLACK_HOST)
    assert json.loads(request.content) == {
        "text": "&lt;!channel&gt; shop &amp; &lt;https\u2236//x\u2024test|y&gt;"
    }


@pytest.mark.parametrize(
    "name, shown",
    [
        ("https://evil.test/login", "https\u2236//evil\u2024test/login"),
        ("www.evil.test", "www\u2024evil\u2024test"),
        ("pay at evil.test now.", "pay at evil\u2024test now."),
        ("mail carol@acme.test", "mail carol@acme\u2024test"),
        ("evil\uff0etest", "evil\u2024test"),  # full-width full stop
        ("evil\u3002test", "evil\u2024test"),  # ideographic full stop
        ("evil\uff61test", "evil\u2024test"),  # half-width ideographic full stop
    ],
)
def test_slack_makes_no_link_of_a_bare_url_or_domain(
    slack, receiver, clock, send, name, shown
):
    """Slack links bare URLs and domains by itself: each dot inside a word and each
    `://` gets a look-alike that no link has."""
    delivery = only(notify([slack], payload={"line": f"[acme] {name} is down."}))

    send(delivery)

    (request,) = receiver.to(SLACK_HOST)
    assert json.loads(request.content) == {"text": f"[acme] {shown} is down."}


@pytest.mark.parametrize(
    "status, body, error",
    [
        (404, b"no_service", "no_service"),
        (403, b"invalid_token", "invalid_token"),
        (410, b"channel_is_archived", "channel_is_archived"),
        (400, b"invalid_payload", "invalid_payload"),
        (404, b"No Service <html>", "404"),
        (404, b"a" * 65, "404"),
    ],
)
def test_slack_refusals_end_at_once_with_slacks_word_when_it_is_one(
    slack, receiver, clock, send, status, body, error
):
    receiver.answer(SLACK_HOST, httpx.Response(status, content=body))
    delivery = only(worded([slack]))

    send(delivery)

    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.FAILED,
        Reason.SLACK_REJECTED,
    )
    assert delivery.last_error == error
    (attempt,) = attempts_of(delivery)
    assert (attempt.status_code, attempt.error) == (status, error)


def test_slack_429_waits_its_retry_after_and_503_is_retried(
    slack, receiver, clock, send
):
    receiver.answer(
        SLACK_HOST,
        httpx.Response(429, headers={"Retry-After": "30"}),
        httpx.Response(503),
        httpx.Response(200, content=b"ok"),
    )
    delivery = only(worded([slack]))

    send(delivery)
    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.next_attempt_at >= clock.now + timedelta(seconds=30)
    due(delivery, clock)
    send(delivery)
    assert delivery.status == DeliveryStatus.PENDING
    due(delivery, clock)
    send(delivery)

    assert delivery.status == DeliveryStatus.SENT
    assert [a.status_code for a in attempts_of(delivery)] == [429, 503, 200]


def test_a_slack_url_that_now_resolves_privately_is_never_called(
    slack, receiver, clock, send, dns
):
    dns[SLACK_HOST] = ["10.0.0.7"]
    delivery = only(worded([slack]))

    send(delivery)

    assert receiver.requests == []
    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.FAILED,
        Reason.BLOCKED_ADDRESS,
    )


# --- email ---------------------------------------------------------------------------


def test_a_mailbox_gets_the_subject_and_text_from_pulses_sender(
    mailbox, clock, send, acme
):
    delivery = only(worded([mailbox]))

    send(delivery)

    (message,) = django_mail.outbox
    assert message.recipients() == [TO]
    assert message.from_email == "Pulse <alerts@pulse.test>"
    assert (message.subject, message.body) == (
        "[Pulse] acme: report 7",
        "Report 7 is ready.\nIt covers the week.",
    )
    parsed = message.message()
    assert parsed["Auto-Submitted"] == "auto-generated"
    assert parsed["Message-ID"] == f"<{delivery.public_id}@pulse.test>"
    assert parsed["In-Reply-To"] is None
    assert delivery.status == DeliveryStatus.SENT
    row = OutgoingMail.objects.get()
    assert (row.kind, row.organization_id) == (OutgoingMail.Kind.ALERT, acme.pk)


def test_a_repeat_of_one_delivery_has_the_same_message_id(
    mailbox, clock, send, monkeypatch
):
    real = mail.send
    calls = []

    def accepted_then_refused(*args, **kwargs):
        calls.append(kwargs["message_id"])
        sent = real(*args, **kwargs)
        if len(calls) == 1:
            raise mail.MailRefused(451, "try later", permanent=False)
        return sent

    monkeypatch.setattr(mail, "send", accepted_then_refused)
    delivery = only(worded([mailbox]))

    send(delivery)
    due(delivery, clock)
    send(delivery)

    first, second = django_mail.outbox
    assert first.message()["Message-ID"] == second.message()["Message-ID"]
    assert calls == [delivery.public_id, delivery.public_id]


def test_an_ending_mail_answers_the_opening_one(mailbox, clock, send):
    opened, ended = opened_and_ended(mailbox)

    send(opened)
    send(ended)

    first, second = (m.message() for m in django_mail.outbox)
    assert second["In-Reply-To"] == first["Message-ID"]
    assert second["References"] == first["Message-ID"]


def test_a_line_break_in_a_subject_adds_no_header(mailbox, clock, send):
    delivery = only(
        notify(
            [mailbox],
            payload={"subject": "shop\r\nBcc: x@y.test", "text": "Down."},
        )
    )

    send(delivery)

    (message,) = django_mail.outbox
    assert message.message()["Bcc"] is None
    assert message.recipients() == [TO]


@pytest.mark.parametrize(
    "raised, outcome, error",
    [
        (
            mail.MailRefused(451, "4.7.1 try again later", permanent=False),
            AttemptOutcome.REJECTED,
            "relay_refused",
        ),
        (
            mail.MailRefused(535, "auth failed", permanent=False),
            AttemptOutcome.REJECTED,
            "relay_refused",
        ),
        (
            mail.MailRefused(
                454, "4.7.1 relay access denied", permanent=False, at_recipient=True
            ),
            AttemptOutcome.REJECTED,
            "recipient_refused",
        ),
        (mail.MailUnavailable("no answer"), AttemptOutcome.ERROR, "relay_unavailable"),
        (
            mail.MailUnavailable("no answer", at_recipient=True),
            AttemptOutcome.ERROR,
            "recipient_unanswered",
        ),
        (mail.MailOff("mail is off"), AttemptOutcome.ERROR, "mail_off"),
    ],
)
def test_a_relay_that_says_not_now_is_retried(
    mailbox, clock, send, monkeypatch, raised, outcome, error
):
    answers = [raised]

    def relay(*args, **kwargs):
        if answers:
            raise answers.pop()
        return mail.SentMail("<x@pulse.test>", 250, "ok")

    monkeypatch.setattr(mail, "send", relay)
    delivery = only(worded([mailbox]))

    send(delivery)
    assert delivery.status == DeliveryStatus.PENDING
    due(delivery, clock)
    send(delivery)

    assert delivery.status == DeliveryStatus.SENT
    first, second = attempts_of(delivery)
    assert (first.outcome, first.error) == (outcome, error)
    assert second.status_code == 250


def test_a_mail_limit_waits_for_its_slot(mailbox, clock, send, monkeypatch):
    answers = [mail.MailRateLimited(timedelta(minutes=20))]

    def relay(*args, **kwargs):
        if answers:
            raise answers.pop()
        return mail.SentMail("<x@pulse.test>", 250, "ok")

    monkeypatch.setattr(mail, "send", relay)
    delivery = only(worded([mailbox]))

    send(delivery)

    assert delivery.status == DeliveryStatus.PENDING
    assert delivery.next_attempt_at >= clock.now + timedelta(minutes=20)
    (attempt,) = attempts_of(delivery)
    assert attempt.error == "rate_limited"


@pytest.mark.parametrize(
    "script, counted",
    [
        ({"answers": {"RCPT": "454 4.7.1 Relay access denied"}}, False),
        ({"answers": {"RCPT": "421 4.7.0 Try again later"}}, False),
        ({"holds": "RCPT"}, False),
        ({"answers": {"MAIL": "454 4.7.1 Sender not allowed"}}, True),
        ({"greeting": "421 4.3.2 Service not available"}, True),
    ],
)
def test_only_a_relay_failing_before_it_has_the_recipient_degrades_pulse(
    mail_on, send, relay, settings, script, counted
):
    """Five deliveries refused at RCPT, an organization's address, leave
    /ready/pipeline's `delivering` ok; refused at MAIL or the greeting, Pulse's own
    sender or the relay itself, they fail it (ADR 0058)."""
    settings.PULSE_DELIVERY_TIMEOUT_S = 1
    for n in range(5):
        relay(**script)
        to = Destination.objects.create(
            scope=Scope.ORGANIZATION,
            name=f"Ops mail {n}",
            type=DestinationType.EMAIL,
            config={"to": f"ops{n}@acme.test"},
        )
        send(only(worded([to], dedup_key=f"report:{n}", occurred_at=database_clock())))

    assert pipeline.delivering().ok is not counted


def test_a_recipient_refused_for_good_ends_at_once_without_any_address(
    mailbox, clock, send, relay, caplog
):
    """Through a relay that names the recipient and where it forwards to."""
    relay({"RCPT": f"550 5.1.1 <{TO}>: forwards to carol@globex.test, no such user"})
    delivery = only(worded([mailbox]))

    send(delivery)

    assert (delivery.status, delivery.reason) == (
        DeliveryStatus.FAILED,
        Reason.EMAIL_REJECTED,
    )
    (attempt,) = attempts_of(delivery)
    assert (attempt.outcome, attempt.status_code) == (AttemptOutcome.REJECTED, 550)
    assert attempt.error == "550 5.1.1 <[...]>: forwards to [...], no such user"
    assert delivery.last_error == attempt.error
    for address in (TO, "carol@globex.test"):
        assert address not in caplog.text


def test_a_mail_is_queued_with_a_hard_limit_for_a_whole_smtp_conversation(
    mailbox, slack, clock, published, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        notification = worded([mailbox, slack])

    limits = {
        m.args[0]: m.options["time_limit"]
        for m in published
        if m.task == "notifications.tasks.send_delivery"
    }
    by_type = {d.destination.type: limits[d.pk] for d in notification.deliveries.all()}
    assert by_type == {"email": 70, "slack": 15}


def test_a_mail_attempt_holds_its_lease_as_long_as_its_hard_limit(mailbox, clock, acme):
    delivery = only(worded([mailbox]))

    claimed = deliveries.claim(acme, delivery.pk)

    assert isinstance(claimed, deliveries.Claimed)
    delivery.refresh_from_db()
    assert delivery.lease_expires_at == START + timedelta(seconds=75)


def test_a_reply_without_a_code_is_retried_as_unreadable(
    mailbox, clock, send, monkeypatch
):
    """smtplib gives -1 for a reply whose code is not three digits."""

    def relay(*args, **kwargs):
        raise mail.MailRefused(-1, "garbled", permanent=False)

    monkeypatch.setattr(mail, "send", relay)
    delivery = only(worded([mailbox]))

    send(delivery)

    assert delivery.status == DeliveryStatus.PENDING
    (attempt,) = attempts_of(delivery)
    assert (attempt.outcome, attempt.status_code, attempt.error) == (
        AttemptOutcome.ERROR,
        None,
        "unreadable_reply",
    )
    assert delivery.last_status_code is None


def test_mail_is_sent_for_the_organization_it_runs_in(
    mailbox, clock, send, monkeypatch, acme
):
    seen = []

    def relay(*args, **kwargs):
        seen.append((kwargs["kind"], kwargs["organization"].pk, kwargs["timeout"]))
        return mail.SentMail("<x@pulse.test>", 250, "ok")

    monkeypatch.setattr(mail, "send", relay)

    send(only(worded([mailbox])))

    assert seen == [(OutgoingMail.Kind.ALERT, acme.pk, 5)]


def test_a_late_attempt_says_so_in_slack_and_in_mail(
    slack, mailbox, receiver, clock, send
):
    notification = worded([slack, mailbox])
    clock.to(START + timedelta(minutes=7))

    for delivery in notification.deliveries.order_by("id"):
        send(delivery)

    (request,) = receiver.to(SLACK_HOST)
    assert json.loads(request.content)["text"] == (
        "Report 7 is ready. Sent 7 minutes after the event."
    )
    (message,) = django_mail.outbox
    assert message.body.startswith("Sent 7 minutes after the event.\n\n")


def test_nothing_of_the_address_or_the_slack_url_is_kept_or_logged(
    slack, mailbox, receiver, clock, send, caplog
):
    receiver.answer(SLACK_HOST, httpx.Response(404, content=b"no_service"))
    notification = worded([slack, mailbox])

    with caplog.at_level("INFO"):
        for delivery in notification.deliveries.order_by("id"):
            send(delivery)

    kept = " ".join(
        f"{a.error} {a.target_shown}" for a in DeliveryAttempt.objects.all()
    ) + " ".join(f"{d.last_error}" for d in Delivery.objects.all())
    assert "s3cretToken" not in kept and "s3cretToken" not in caplog.text
    assert "T0ACME/B0OPS/s3cret" not in caplog.text
    logged = [r for r in caplog.records if r.name.startswith("notifications")]
    assert logged
    assert all(TO not in r.getMessage() for r in logged)
