"""core.mail through Pulse's SMTP backend, against a scripted relay on a local port."""

import importlib
import json
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import suppress
from dataclasses import dataclass, field

import pytest
from django.core.mail import mailers

from core import mail
from core.mail import MailRefused, MailUnavailable, SMTPBackend
from core.models import OutgoingMail

PASSWORD = "relay-password-0123"
USER = "pulse-relay-user"


@dataclass
class FakeRelay:
    """One SMTP conversation on a free local port, in a thread. Each command gets
    its answer from `answers` (by verb; "END" is the answer after the message),
    or a 250. At the verb `holds`, it stops answering."""

    answers: dict[str, str] = field(default_factory=dict)
    greets: bool = True
    greeting: str = "220 relay.test ESMTP"
    holds: str | None = None
    offers: tuple[str, ...] = ("AUTH PLAIN",)
    commands: list[str] = field(default_factory=list)
    data: bytes = b""

    def __post_init__(self) -> None:
        self.server = socket.create_server(("127.0.0.1", 0))
        self.server.settimeout(5)
        self.port: int = self.server.getsockname()[1]
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self) -> None:
        try:
            conn, _ = self.server.accept()
        except OSError:
            return
        conn.settimeout(5)
        with conn, conn.makefile("rb") as lines:
            if not self.greets:
                conn.recv(1)  # holds the connection until the client gives up
                return
            self.say(conn, self.greeting)
            for raw in lines:
                line = raw.decode().rstrip("\r\n")
                self.commands.append(line)
                verb = line.split(" ", 1)[0].upper()
                if verb == self.holds:
                    conn.recv(1)
                    return
                if verb == "EHLO":
                    features = ["relay.test", *self.offers, "8BITMIME"]
                    for feature in features[:-1]:
                        self.say(conn, f"250-{feature}")
                    self.say(conn, f"250 {features[-1]}")
                elif verb == "DATA":
                    answer = self.answers.get(
                        "DATA", "354 End data with <CR><LF>.<CR><LF>"
                    )
                    self.say(conn, answer)
                    if answer.startswith("354"):
                        self.data = b"".join(iter(lines.readline, b".\r\n"))
                        self.say(
                            conn,
                            self.answers.get("END", "250 2.0.0 Ok: queued as AB12"),
                        )
                elif verb == "QUIT":
                    self.say(conn, "221 2.0.0 Bye")
                    return
                elif verb == "AUTH":
                    self.say(conn, self.answers.get(verb, "235 2.7.0 Accepted"))
                else:
                    self.say(conn, self.answers.get(verb, "250 2.0.0 Ok"))

    @staticmethod
    def say(conn: socket.socket, line: str) -> None:
        conn.sendall(line.encode() + b"\r\n")

    def verbs(self) -> list[str]:
        return [command.split(" ", 1)[0].upper() for command in self.commands]

    def close(self) -> None:
        with suppress(OSError):
            self.server.shutdown(socket.SHUT_RDWR)  # wakes a thread in accept()
        self.server.close()
        self.thread.join(timeout=6)


def relay_mailers(relay: FakeRelay, **options: object) -> dict[str, object]:
    return {
        "default": {
            "BACKEND": "core.mail.SMTPBackend",
            "OPTIONS": {"host": "127.0.0.1", "port": relay.port, **options},
        }
    }


@pytest.fixture
def relay(settings) -> Iterator[Callable[..., FakeRelay]]:
    """relay(answers={...}, use_tls=..., username=..., password=...): a fake relay,
    with mail on and pointed at it."""
    started: list[FakeRelay] = []
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_EMAIL_USER = USER
    settings.PULSE_EMAIL_PASSWORD = PASSWORD

    def start(
        answers: dict[str, str] | None = None,
        *,
        greets: bool = True,
        greeting: str = "220 relay.test ESMTP",
        holds: str | None = None,
        offers: tuple[str, ...] = ("AUTH PLAIN",),
        **options: object,
    ) -> FakeRelay:
        fake = FakeRelay(
            answers or {}, greets=greets, greeting=greeting, holds=holds, offers=offers
        )
        started.append(fake)
        settings.MAILERS = relay_mailers(fake, **options)
        return fake

    yield start
    for fake in started:
        fake.close()


def send_one(**overrides: object) -> mail.SentMail:
    arguments: dict[str, object] = {
        "to": "bob@globex.test",
        "subject": "Down: shop checkout",
        "body": "The monitor failed three checks in a row.",
        "timeout": 5,
    }
    arguments.update(overrides)
    return mail.transport(**arguments)  # type: ignore[arg-type]


def test_a_message_the_relay_accepts_returns_its_answer(relay):
    fake = relay()

    sent = send_one()

    assert (sent.reply_code, sent.reply_text) == (250, "2.0.0 Ok: queued as AB12")
    assert fake.verbs() == ["EHLO", "MAIL", "RCPT", "DATA", "QUIT"]
    assert fake.commands[1] == "mail from:<alerts@pulse.test>"
    assert fake.commands[2] == "rcpt to:<bob@globex.test>"
    assert f"Message-ID: {sent.message_id}".encode() in fake.data
    assert b"The monitor failed three checks in a row." in fake.data


def test_the_relay_login_is_sent_when_both_are_set(relay):
    fake = relay(username=USER, password=PASSWORD)

    send_one()

    assert fake.verbs() == ["EHLO", "AUTH", "MAIL", "RCPT", "DATA", "QUIT"]


def test_an_international_domain_reaches_the_relay_in_ascii(relay):
    fake = relay()

    send_one(to="ops@bücher.test")

    assert fake.commands[2] == "rcpt to:<ops@xn--bcher-kva.test>"


@pytest.mark.parametrize(
    "answers, code, permanent",
    [
        ({"RCPT": "550 5.1.1 Recipient address rejected"}, 550, True),
        ({"RCPT": "451 4.3.0 Try again later"}, 451, False),
        ({"END": "554 5.7.1 Message refused"}, 554, False),
        ({"DATA": "451 4.3.0 Not now"}, 451, False),
    ],
)
def test_a_refusal_says_whether_it_is_final(relay, caplog, answers, code, permanent):
    relay(answers)

    with pytest.raises(MailRefused) as refused:
        send_one()

    assert (refused.value.code, refused.value.permanent) == (code, permanent)
    assert [r.levelname for r in caplog.records if r.name == "core.mail"] == ["WARNING"]


@pytest.mark.parametrize(
    "answers, options",
    [
        (
            {"AUTH": "535 5.7.8 Authentication credentials invalid"},
            {"username": USER, "password": PASSWORD},
        ),
        ({"MAIL": "553 5.7.1 Sender address rejected: not owned by user"}, {}),
    ],
)
def test_a_refused_login_or_sender_is_the_operators_error(
    relay, caplog, answers, options
):
    fake = relay(answers, **options)

    with pytest.raises(MailRefused) as refused:
        send_one()

    assert refused.value.permanent is False, "fixed by the operator, then sent again"
    assert [r.levelname for r in caplog.records if r.name == "core.mail"] == ["ERROR"]
    assert "RCPT" not in fake.verbs()


@pytest.mark.parametrize(
    "answers, options, at_recipient",
    [
        ({"RCPT": "454 4.7.1 Relay access denied"}, {}, True),
        ({"RCPT": "550 5.1.1 Recipient address rejected"}, {}, True),
        ({"DATA": "451 4.3.0 Not now"}, {}, True),
        ({"END": "554 5.7.1 Message refused"}, {}, True),
        ({"MAIL": "454 4.7.1 Sender not allowed"}, {}, False),
        (
            {"AUTH": "454 4.7.0 Temporary authentication failure"},
            {"username": USER, "password": PASSWORD},
            False,
        ),
    ],
)
def test_a_refusal_says_whether_it_came_once_the_relay_had_the_recipient(
    relay, answers, options, at_recipient
):
    """From RCPT on, the organization's address may be the cause (ADR 0058)."""
    relay(answers, **options)

    with pytest.raises(MailRefused) as refused:
        send_one()

    assert refused.value.at_recipient is at_recipient


@pytest.mark.parametrize("holds, at_recipient", [("RCPT", True), ("MAIL", False)])
def test_no_answer_says_whether_the_relay_had_the_recipient(relay, holds, at_recipient):
    relay(holds=holds)

    with pytest.raises(MailUnavailable) as unavailable:
        send_one(timeout=1)

    assert unavailable.value.at_recipient is at_recipient


@pytest.mark.parametrize("step", ["rcpt", "data"])
def test_a_secure_connection_broken_once_the_relay_had_the_recipient_says_so(
    relay, caplog, monkeypatch, step
):
    def breaks(self, *args, **kwargs):
        raise ssl.SSLEOFError(8, "EOF occurred in violation of protocol")

    monkeypatch.setattr(f"smtplib.SMTP.{step}", breaks)
    relay()

    with pytest.raises(MailUnavailable) as unavailable:
        send_one()

    assert unavailable.value.at_recipient is True
    (line,) = [r for r in caplog.records if r.name == "core.mail"]
    assert line.levelname == "WARNING", "not the operator's TLS settings"
    assert "no secure connection" not in line.getMessage()


def test_a_relay_that_refuses_at_its_greeting_is_unavailable(relay):
    relay(greeting="421 4.3.2 Service not available")

    with pytest.raises(MailUnavailable) as unavailable:
        send_one()

    assert unavailable.value.at_recipient is False


def test_a_relay_that_never_answers_ends_within_the_timeout(relay):
    relay(greets=False)

    started = time.monotonic()
    with pytest.raises(MailUnavailable):
        send_one(timeout=1)

    assert time.monotonic() - started < 2


def test_a_relay_that_is_not_listening_is_unavailable(settings, relay, caplog):
    fake = relay()
    fake.close()

    with pytest.raises(MailUnavailable):
        send_one()

    assert [r.levelname for r in caplog.records if r.name == "core.mail"] == ["WARNING"]


def test_without_starttls_offered_nothing_is_sent_in_clear(relay, caplog):
    fake = relay(offers=("AUTH PLAIN",), use_tls=True)

    with pytest.raises(MailUnavailable) as unavailable:
        send_one()

    assert "MAIL" not in fake.verbs()
    (line,) = [r for r in caplog.records if r.name == "core.mail"]
    assert line.levelname == "ERROR"
    assert "no secure connection" in str(unavailable.value)
    assert "no login" not in str(unavailable.value)


class LooksLikeTLS:
    """A plain socket that passes for the TLS socket STARTTLS would leave."""

    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    @property  # type: ignore[misc]
    def __class__(self) -> type:
        return ssl.SSLSocket

    def __getattr__(self, name: str) -> object:
        return getattr(self._sock, name)


def pretend_starttls(self, *args, **kwargs):
    self.ehlo_or_helo_if_needed()
    reply = self.docmd("STARTTLS")
    self.sock = LooksLikeTLS(self.sock)
    self.file = None
    self.helo_resp = self.ehlo_resp = None
    self.esmtp_features = {}
    self.does_esmtp = False
    return reply


def test_a_relay_that_offers_no_login_after_starttls_is_the_operators_setting(
    relay, caplog, monkeypatch
):
    monkeypatch.setattr("smtplib.SMTP.starttls", pretend_starttls)
    fake = relay(
        {"STARTTLS": "220 2.0.0 Ready to start TLS"},
        offers=("STARTTLS",),
        use_tls=True,
        username=USER,
        password=PASSWORD,
    )

    with pytest.raises(MailUnavailable) as unavailable:
        send_one()

    assert fake.verbs()[:3] == ["EHLO", "STARTTLS", "EHLO"]
    assert "MAIL" not in fake.verbs()
    (line,) = [r for r in caplog.records if r.name == "core.mail"]
    assert line.levelname == "ERROR"
    assert "no login" in str(unavailable.value)
    assert "no secure connection" not in str(unavailable.value)


def test_a_relay_that_offers_no_login_is_the_operators_setting(relay, caplog):
    fake = relay(offers=(), username=USER, password=PASSWORD)

    with pytest.raises(MailUnavailable) as unavailable:
        send_one()

    assert "MAIL" not in fake.verbs()
    (line,) = [r for r in caplog.records if r.name == "core.mail"]
    assert line.levelname == "ERROR"
    assert "no secure connection" not in str(unavailable.value)
    assert "PULSE_EMAIL_USER" in line.getMessage()


def test_a_certificate_that_fails_verification_stops_the_message(
    relay, caplog, monkeypatch
):
    def wrong_name(self, **kwargs):
        raise ssl.SSLCertVerificationError(
            1, "certificate verify failed: Hostname mismatch"
        )

    monkeypatch.setattr("smtplib.SMTP.starttls", wrong_name)
    fake = relay(offers=("STARTTLS", "AUTH PLAIN"), use_tls=True)

    with pytest.raises(MailUnavailable):
        send_one()

    assert "MAIL" not in fake.verbs()
    (line,) = [r for r in caplog.records if r.name == "core.mail"]
    assert line.levelname == "ERROR"
    assert "Hostname mismatch" in line.getMessage() + json.dumps(
        line.__dict__, default=str
    )


def test_the_production_backend_verifies_the_relays_certificate_and_name(settings):
    settings.MAILERS = importlib.import_module("config.settings").MAILERS
    backend = mailers.default

    assert isinstance(backend, SMTPBackend)
    assert backend.ssl_context.check_hostname is True
    assert backend.ssl_context.verify_mode == ssl.CERT_REQUIRED


@pytest.mark.parametrize(
    "answers, options",
    [
        ({}, {"username": USER, "password": PASSWORD}),
        ({"RCPT": "550 5.1.1 <bob@globex.test>: Recipient address rejected"}, {}),
        (
            {"AUTH": f"535 5.7.8 {USER} not accepted"},
            {"username": USER, "password": PASSWORD},
        ),
    ],
)
def test_no_log_line_holds_the_address_the_content_or_the_login(
    relay, logged, answers, options
):
    relay(answers, **options)

    try:
        send_one()
    except MailRefused as refused:
        assert "bob@globex.test" not in str(refused)
        assert USER not in str(refused)

    lines = [line for line in logged() if line["logger"] == "core.mail"]
    assert len(lines) == 1
    text = json.dumps(lines)
    for secret in ("bob@", "Down: shop", "three checks", USER, PASSWORD):
        assert secret not in text
    assert lines[0]["recipient_domain"] == "globex.test"


@pytest.mark.parametrize(
    "to, rcpt",
    [
        ("ops@bücher.test", "550 5.1.1 <ops@xn--bcher-kva.test>: Recipient rejected"),
        ("ops@bücher.test", "550 5.1.1 <ops@bücher.test>: Recipient rejected"),
        ("bob@globex.test", "550 5.1.1 alias of carol@acme.test: mailbox full"),
        ("bob@globex.test", "550 5.1.1 <BOB@GLOBEX.TEST> unknown"),
    ],
)
def test_a_refusal_keeps_no_address_in_any_form(relay, to, rcpt):
    relay({"RCPT": rcpt})

    with pytest.raises(MailRefused) as refused:
        send_one(to=to)

    assert "@" not in refused.value.text
    assert refused.value.text.startswith("5.1.1 ")


# --- What send records of each outcome ---


def send_for(organization) -> mail.SentMail:
    return mail.send(
        "bob@globex.test",
        "Down: shop",
        "Failed.",
        kind=OutgoingMail.Kind.ALERT,
        organization=organization,
        timeout=1,
    )


def test_an_accepted_message_is_recorded_with_the_relays_code(relay, acme):
    relay()

    send_for(acme)

    assert list(OutgoingMail.objects.values_list("result", "reply_code")) == [
        ("sent", 250)
    ]


@pytest.mark.parametrize(
    "answers, result, code",
    [
        ({"RCPT": "550 5.1.1 Recipient address rejected"}, "refused_permanent", 550),
        ({"RCPT": "451 4.3.0 Try again later"}, "refused_temporary", 451),
        ({"MAIL": "553 5.7.1 Sender address rejected"}, "refused_temporary", 553),
    ],
)
def test_a_refused_message_is_recorded_with_the_relays_code(
    relay, acme, answers, result, code
):
    relay(answers)

    with pytest.raises(MailRefused):
        send_for(acme)

    assert list(OutgoingMail.objects.values_list("result", "reply_code")) == [
        (result, code)
    ]


def test_a_message_the_relay_never_answered_is_recorded_without_a_code(relay, acme):
    relay(greets=False)

    with pytest.raises(MailUnavailable):
        send_for(acme)

    assert list(OutgoingMail.objects.values_list("result", "reply_code")) == [
        ("unavailable", None)
    ]
