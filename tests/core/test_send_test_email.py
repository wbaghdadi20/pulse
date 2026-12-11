"""manage.py send_test_email: the operator's proof that the relay takes Pulse's mail.
Not recorded and outside the limits."""

from io import StringIO

import pytest
from django.core import mail as django_mail
from django.core.management import call_command
from django.core.management.base import CommandError

from core.models import OutgoingMail
from tests.core.test_mail_smtp import relay  # noqa: F401  (the fixture)


def send_test_email(to: str = "alice@acme.test") -> str:
    out = StringIO()
    call_command("send_test_email", "--to", to, stdout=out)
    return out.getvalue()


@pytest.fixture
def mail_on(settings):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    return settings


@pytest.mark.django_db
def test_it_sends_one_message_and_records_nothing(mail_on):
    printed = send_test_email()

    (message,) = django_mail.outbox
    assert message.recipients() == ["alice@acme.test"]
    assert message.subject == "[Pulse] test"
    assert "smtp.relay.test" in message.body
    assert message.message()["Message-ID"] in printed
    assert "accepted by django.core.mail.backends.locmem.EmailBackend" in printed
    assert not OutgoingMail.objects.exists()


def test_it_prints_the_relays_answer(relay):  # noqa: F811
    relay()

    printed = send_test_email()

    assert "relay answered 250 2.0.0 Ok: queued as AB12" in printed


def test_a_refusal_ends_it_with_the_relays_answer(relay):  # noqa: F811
    relay({"RCPT": "550 5.1.1 Recipient address rejected"})

    with pytest.raises(CommandError, match="MailRefused: 550 5.1.1 Recipient"):
        send_test_email()


def test_an_unreachable_relay_ends_it(relay):  # noqa: F811
    relay().close()

    with pytest.raises(CommandError, match="MailUnavailable"):
        send_test_email()


def test_with_mail_off_it_says_so():
    with pytest.raises(CommandError, match="mail is off: PULSE_EMAIL_HOST is empty"):
        send_test_email()


def test_a_recipient_that_is_not_one_address_ends_it(mail_on):
    with pytest.raises(CommandError, match="not one plain address"):
        send_test_email("alice@acme.test, bob@globex.test")

    assert django_mail.outbox == []
