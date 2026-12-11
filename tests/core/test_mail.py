"""core.mail: what a message is made of, and what no value passed in can add to it."""

import pytest
from django.core import mail as django_mail
from django.core.mail import mailers
from django.core.mail.backends.locmem import EmailBackend as InMemory

from core import mail
from core.mail import MailOff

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
