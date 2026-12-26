"""core.mail: what a message is made of, and what no value passed in can add to it."""

import uuid
from datetime import timedelta

import pytest
from django.core import mail as django_mail
from django.core.mail import mailers
from django.core.mail.backends.locmem import EmailBackend as InMemory
from django.db import IntegrityError, connection, transaction

from accounts import tasks as account_tasks
from core import mail
from core.mail import MailOff
from core.models import OutgoingMail
from core.views import HealthView
from orgs import tasks as org_tasks

TO = "bob@globex.test"


@pytest.fixture
def mail_on(settings):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    return settings


def transport(to: str = TO, subject: str = "Down: shop", body: str = "Failed.", **kw):
    return mail.transport(to, subject, body, timeout=5, **kw)


def only_message() -> django_mail.EmailMessage:
    (message,) = django_mail.outbox
    return message


def test_tests_send_nothing_over_the_network():
    assert type(mailers.default) is InMemory


@pytest.mark.parametrize(
    "login, words, expected",
    [
        ("u", "SMTP AUTH extension not supported", "SMTP AUTH extension not supported"),
        ("apikey", "535 apikey not accepted", "535 [...] not accepted"),
        ("pulse@acme.test", "535 <PULSE@acme.test> rejected", "535 <[...]> rejected"),
    ],
)
def test_the_relays_words_lose_the_login_only_where_it_stands_alone(
    settings, login, words, expected
):
    settings.PULSE_EMAIL_USER = login
    settings.PULSE_EMAIL_PASSWORD = ""

    assert mail.shown(words, TO) == expected


def test_a_message_arrives_as_given(mail_on):
    sent = transport(headers={"X-Pulse-Monitor": "42"})

    message = only_message()
    assert message.from_email == "Pulse <alerts@pulse.test>"
    assert message.recipients() == [TO]
    assert (message.subject, message.body) == ("Down: shop", "Failed.")
    parsed = message.message()
    assert parsed.get_content_type() == "text/plain"
    assert parsed["X-Pulse-Monitor"] == "42"
    assert parsed["Message-ID"] == sent.message_id
    assert sent.message_id.endswith("@pulse.test>"), (
        "the sender's domain, not the host's"
    )
    assert (sent.reply_code, sent.reply_text) == (None, None)


def test_a_message_id_given_is_the_messages_at_the_senders_domain(mail_on):
    given = uuid.UUID("0b5e6f3c-8d0a-4b1e-9f2a-1c3d5e7f9a0b")

    first = transport(message_id=given)
    again = transport(message_id=given)

    assert first.message_id == again.message_id == f"<{given}@pulse.test>"
    assert django_mail.outbox[0].message()["Message-ID"] == f"<{given}@pulse.test>"
    assert mail.message_id_of(given) == f"<{given}@pulse.test>"


def test_without_a_message_id_each_message_gets_a_new_one(mail_on):
    first, second = transport(), transport()

    assert first.message_id != second.message_id


def test_accents_and_empty_parts_are_sent(mail_on):
    transport(subject="Panne : café", body="Échec à 03:00.")
    transport(subject="", body="")

    first, second = django_mail.outbox
    assert first.message()["Subject"] == "Panne : café"
    assert "Échec" in first.message().get_content()
    assert second.subject == ""


@pytest.mark.parametrize(
    "breaker", ["\r\n", "\n", "\r", "\u2028", "\u2029", "\u0085", "\x00", "\t", "\x0b"]
)
def test_a_line_break_in_the_subject_adds_no_header(mail_on, breaker):
    transport(subject=f"Down{breaker}Bcc: x@y.test")

    message = only_message()
    parsed = message.message()
    assert parsed["Bcc"] is None
    assert parsed["Subject"] == "Down" + " " * len(breaker) + "Bcc: x@y.test"
    assert message.recipients() == [TO]
    assert b"\nBcc:" not in message.message().as_bytes()


@pytest.mark.parametrize("breaker", ["\r\n", "\u2028", "\x00"])
def test_a_line_break_in_a_header_value_adds_no_header(mail_on, breaker):
    transport(headers={"X-Pulse-Monitor": f"42{breaker}Bcc: x@y.test"})

    parsed = only_message().message()
    assert parsed["Bcc"] is None
    assert parsed["X-Pulse-Monitor"] == "42" + " " * len(breaker) + "Bcc: x@y.test"
    assert only_message().recipients() == [TO]


@pytest.mark.parametrize(
    "name",
    [
        "Bcc",
        "bcc",
        "Cc",
        "From",
        "To",
        "Sender",
        "Reply-To",
        "Return-Path",
        "Message-ID",
        "Date",
        "Subject",
        "MIME-Version",
        "Content-Type",
        "content-transfer-encoding",
        "X Bad",
        "X:Bad",
        "X-Bad\r\nBcc",
        "",
        "X-é",
        "X" * 65,
    ],
)
def test_a_header_name_pulse_does_not_allow_is_refused(mail_on, name):
    with pytest.raises(ValueError):
        transport(headers={name: "value"})

    assert django_mail.outbox == []


@pytest.mark.parametrize(
    "to",
    [
        f"{TO}\n",
        f"{TO}\r\nBcc: x@y.test",
        f"{TO}\u2028",
        f"{TO}\x00",
        f"{TO}, carol@acme.test",
        "no-at-sign",
        f"Bob <{TO}>",
        "",
    ],
)
def test_a_recipient_that_is_not_one_plain_address_is_refused(mail_on, to):
    with pytest.raises(ValueError):
        transport(to=to)

    assert django_mail.outbox == []


def test_with_mail_off_nothing_is_sent(settings):
    settings.PULSE_EMAIL_FROM = "alerts@pulse.test"

    with pytest.raises(MailOff):
        transport()

    assert django_mail.outbox == []


# --- send: the record and the guards ---


def send(organization, to: str = TO, **kw):
    return mail.send(
        to,
        "Down: shop",
        "Failed.",
        kind=OutgoingMail.Kind.ALERT,
        organization=organization,
        timeout=5,
        **kw,
    )


def test_a_sent_message_is_recorded_without_who_or_what(mail_on, acme):
    send(acme, to="Bob.Smith@Globex.TEST")

    (row,) = OutgoingMail.objects.all()
    assert (row.kind, row.organization, row.recipient_domain, row.result) == (
        "alert",
        acme,
        "globex.test",
        "sent",
    )
    assert row.reply_code is None, "the in-memory mailer has no relay to answer"
    assert row.created_at is not None


def test_the_record_has_no_column_for_an_address_or_the_content():
    """A new column is a decision: this test names every one there is."""
    assert {field.name for field in OutgoingMail._meta.concrete_fields} == {
        "id",
        "created_at",
        "kind",
        "organization",
        "recipient_domain",
        "result",
        "reply_code",
    }


def test_with_mail_off_nothing_is_sent_or_recorded(settings, acme):
    with pytest.raises(MailOff):
        send(acme)

    assert django_mail.outbox == []
    assert not OutgoingMail.objects.exists()


@pytest.mark.parametrize("to", [f"{TO}\r\nBcc: x@y.test", "no-at-sign"])
def test_a_bad_recipient_is_refused_before_anything_is_recorded(mail_on, acme, to):
    with pytest.raises(ValueError):
        send(acme, to=to)

    assert not OutgoingMail.objects.exists()


def test_a_bad_header_is_refused_before_anything_is_recorded(mail_on, acme):
    with pytest.raises(ValueError):
        send(acme, headers={"Bcc": "x@y.test"})

    assert not OutgoingMail.objects.exists()


@pytest.mark.parametrize("sending", ["send", "transport"])
def test_mail_is_never_sent_while_serving_a_request(
    mail_on, acme, anon, monkeypatch, sending
):
    def sends(self, request):
        send(acme) if sending == "send" else transport()

    monkeypatch.setattr(HealthView, "get", sends)

    with pytest.raises(RuntimeError, match="request"):
        anon.get("/health")

    assert django_mail.outbox == []
    assert not OutgoingMail.objects.exists()


def test_after_a_request_a_task_in_the_same_thread_may_send(mail_on, acme, anon):
    anon.get("/health")

    send(acme)

    assert len(django_mail.outbox) == 1


def test_mail_is_never_sent_inside_the_callers_transaction(mail_on, committed):
    with pytest.raises(RuntimeError, match="durable"):
        with transaction.atomic():
            send(committed)

    assert django_mail.outbox == []
    assert not OutgoingMail.objects.exists()


def test_a_task_of_one_organization_cannot_send_for_another(mail_on, globex):
    with pytest.raises(ValueError):
        send(globex)
    with pytest.raises(ValueError):
        send(None)

    assert django_mail.outbox == []
    assert not OutgoingMail.objects.exists()


@pytest.mark.starts_in_public
def test_from_public_mail_is_sent_for_any_organization_or_none(mail_on, globex):
    send(globex)
    send(None)

    assert [row.organization for row in OutgoingMail.objects.order_by("id")] == [
        globex,
        None,
    ]


@pytest.mark.parametrize(
    "public_url", ["https://pulse.example.com", "https://pulse.example.com/"]
)
def test_a_link_carries_its_token_in_the_fragment_on_the_public_url(
    settings, public_url
):
    settings.PULSE_PUBLIC_URL = public_url

    assert mail.link("/password-reset", "t0ken") == (
        "https://pulse.example.com/password-reset#token=t0ken"
    )


SCHEDULE = (30, 60, 120)


@pytest.mark.parametrize("attempt", [0, 1, 2])
def test_a_retry_waits_its_scheduled_delay_plus_at_most_a_tenth(attempt):
    delays = {mail.retry_delay(attempt, SCHEDULE) for _ in range(50)}

    assert all(
        SCHEDULE[attempt] <= d <= SCHEDULE[attempt] * 1.1 for d in delays if d
    ), delays
    assert len(delays) > 1


def test_past_its_schedule_there_is_no_retry():
    assert mail.retry_delay(3, SCHEDULE) is None


def test_a_retry_waits_at_least_as_long_as_the_mail_limit_asked():
    delay = mail.retry_delay(0, SCHEDULE, retry_after=timedelta(minutes=5))

    assert delay == 300


def test_a_mail_limit_shorter_than_the_schedule_keeps_the_schedule():
    delay = mail.retry_delay(1, SCHEDULE, retry_after=timedelta(seconds=1))

    assert delay is not None and 60 <= delay <= 66


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("task", "work", "args"),
    [
        (org_tasks.send_invite_mail, "orgs.invite_mail.attempt", (1, 1)),
        (account_tasks.send_password_reset, "accounts.password_reset.send_link", (1,)),
        (
            account_tasks.send_password_notice,
            "accounts.password_reset.send_notice",
            (1,),
        ),
        (account_tasks.send_mfa_notice, "accounts.mfa_notices.send", (1,)),
    ],
)
def test_a_mail_whose_statement_timed_out_is_tried_again(monkeypatch, task, work, args):
    tried: list[int] = []

    def stuck_once(*args: int) -> None:
        tried.append(args[-1])
        if len(tried) == 1:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SET LOCAL statement_timeout = '10ms'")
                cursor.execute("SELECT pg_sleep(1)")

    monkeypatch.setattr(work, stuck_once)

    assert task.apply(args=args).successful()
    assert tried == [0, 1]


def test_a_mail_whose_statement_failed_otherwise_is_not(monkeypatch):
    def broken(*args: int) -> None:
        raise IntegrityError

    monkeypatch.setattr("accounts.mfa_notices.send", broken)

    result = account_tasks.send_mfa_notice.apply(args=(1,))

    assert isinstance(result.result, IntegrityError)
