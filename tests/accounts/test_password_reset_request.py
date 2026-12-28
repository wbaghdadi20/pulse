"""Asking for a password reset: POST /password-reset answers the same for every
address, and the task mails a link, made in the task, to the account's own address."""

import logging
import re
import statistics
import time
from datetime import datetime, timedelta
from typing import Any

import pytest
from celery.app.trace import LOG_RECEIVED
from django.core import mail as django_mail
from django.utils import timezone
from kombu.utils import json
from kombu.utils.uuid import uuid
from pythonjsonlogger.json import JsonFormatter

from accounts import mailing, password_reset, tasks
from accounts.models import AccountEvent, PasswordReset, User
from core import mail
from core.db import database_clock
from core.logs import logging_config
from core.mail import MailRateLimited, MailRefused, MailUnavailable
from core.models import MailKind, OutgoingMail
from tests.conftest import TenantClient, as_the_worker

pytestmark = [pytest.mark.django_db, pytest.mark.starts_in_public]

EMAIL = "bob@acme.example"
PASSWORD = "a long passphrase only Bob knows"
ASKED = {"detail": "If an account exists, a mail was sent."}
LINK = re.compile(r"https://pulse\.example\.com/password-reset#token=([\w-]+)")


@pytest.fixture
def mail_on(settings):
    settings.PULSE_EMAIL_HOST = "smtp.relay.test"
    settings.PULSE_EMAIL_FROM = "Pulse <alerts@pulse.test>"
    settings.PULSE_PUBLIC_URL = "https://pulse.example.com"
    return settings


@pytest.fixture
def queued(monkeypatch) -> list[tuple[Any, ...]]:
    """The reset tasks queued, by their arguments, instead of sent to a broker."""
    sent: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        tasks.send_password_reset, "delay", lambda *args: sent.append(args)
    )
    return sent


@pytest.fixture
def bob() -> User:
    return User.objects.create_user(EMAIL, PASSWORD)


def ask(email: str = EMAIL, n: int = 1):
    return TenantClient(REMOTE_ADDR=f"198.51.100.{n}").post(
        "/password-reset", {"email": email}, format="json"
    )


def token_in(message: django_mail.EmailMessage) -> str:
    found = LINK.search(str(message.body))
    assert found, message.body
    return found.group(1)


def live_link_exists() -> bool:
    return PasswordReset.objects.filter(expires_at__gt=database_clock()).exists()


# --- the request -------------------------------------------------------------------


def test_with_mail_off_the_route_does_not_exist(queued):
    response = ask()

    assert (response.status_code, response.json()) == (404, {"detail": "Not found."})
    assert queued == []


@pytest.mark.parametrize(
    "body", [{}, {"email": "not an email"}, {"email": "a" * 250 + "@x.io"}]
)
def test_a_body_without_an_email_is_refused(mail_on, queued, body):
    response = TenantClient().post("/password-reset", body, format="json")

    assert response.status_code == 400
    assert "email" in response.json()
    assert queued == []


def test_a_known_and_an_unknown_address_get_the_same_answer(mail_on, queued, bob):
    known = ask(EMAIL, 1)
    unknown = ask("nobody@acme.example", 2)

    assert (known.status_code, known.json()) == (202, ASKED)
    assert (unknown.status_code, unknown.json()) == (202, ASKED)
    differ = {"X-Request-ID"}  # one of its own per request
    assert {k: v for k, v in known.headers.items() if k not in differ} == {
        k: v for k, v in unknown.headers.items() if k not in differ
    }
    assert [user_id for user_id, _ in queued] == [bob.pk, None]


def test_a_known_and_an_unknown_address_take_about_the_same_time(mail_on, queued, bob):
    def elapsed(email: str, n: int) -> float:
        start = time.perf_counter()
        ask(email, n)
        return time.perf_counter() - start

    known = statistics.median(elapsed(EMAIL, n) for n in range(1, 4))
    unknown = statistics.median(elapsed("nobody@acme.example", n) for n in range(4, 7))

    assert abs(known - unknown) < 0.05


def test_the_task_is_queued_with_the_accounts_id_and_the_time_only(
    mail_on, queued, bob
):
    before = database_clock()

    ask("Bob@Acme.Example")

    ((user_id, asked_at),) = queued
    assert user_id == bob.pk
    assert before < asked_at < database_clock()


def test_the_asked_email_reaches_no_log_line_nor_the_workers_received_line(
    mail_on, bob, monkeypatch, caplog
):
    """Through Pulse's log format: the request's own lines, and the line a worker
    writes on receiving each message, built from the message as Celery publishes it."""
    task = tasks.send_password_reset
    published: list[Any] = []

    def publish(args: Any = None, kwargs: Any = None, **options: Any) -> None:
        published.append(task.app.amqp.as_task_v2(uuid(), task.name, args, kwargs))

    monkeypatch.setattr(task, "apply_async", publish)
    caplog.set_level(logging.DEBUG)

    ask(EMAIL, 1)
    ask("nobody@acme.example", 2)

    received = []
    for message in published:
        context = {
            "id": message.headers["id"],
            "name": message.headers["task"],
            "args": message.headers["argsrepr"],
            "kwargs": message.headers["kwargsrepr"],
            "eta": None,
        }
        record = logging.LogRecord(
            "celery.worker.strategy",
            logging.INFO,
            "",
            0,
            LOG_RECEIVED,
            (context,),
            None,
        )
        record.data = context
        received.append(record)
    spec = dict(logging_config("INFO")["formatters"]["json"])
    spec.pop("()")
    formatter = JsonFormatter(**spec)
    lines = [formatter.format(r) for r in [*caplog.records, *received]]
    assert len(published) == 2
    assert all(task.name in line for line in lines[-2:])
    assert "acme.example" not in "\n".join(lines)


# --- the task ----------------------------------------------------------------------


def test_the_link_goes_to_the_accounts_own_address(mail_on, bob):
    tasks.send_password_reset(bob.pk, database_clock())

    (message,) = django_mail.outbox
    assert message.to == [EMAIL]
    assert message.subject == "[Pulse] Reset your password"
    assert "It works once, for 30 minutes. Only the newest link works." in message.body
    token = token_in(message)
    stored = PasswordReset.objects.get(user=bob)
    assert stored.token_hash == password_reset.token_hash(token)
    assert token not in stored.token_hash
    assert stored.expires_at - stored.created_at == timedelta(minutes=30)


def test_the_links_lifetime_is_a_setting(mail_on, bob):
    mail_on.PULSE_PASSWORD_RESET_LINK_MINUTES = 10

    tasks.send_password_reset(bob.pk, database_clock())

    (message,) = django_mail.outbox
    assert "It works once, for 10 minutes. Only the newest link works." in message.body
    stored = PasswordReset.objects.get(user=bob)
    assert stored.expires_at - stored.created_at == timedelta(minutes=10)


def test_the_link_is_mailed_for_the_installation_and_recorded(mail_on, bob):
    tasks.send_password_reset(bob.pk, database_clock())

    row = OutgoingMail.objects.get()
    assert (row.kind, row.organization_id, row.result) == (
        MailKind.PASSWORD_RESET,
        None,
        "sent",
    )


def test_an_unknown_address_gets_nothing_and_its_line_names_no_one(mail_on, caplog):
    caplog.set_level(logging.INFO)
    tasks.send_password_reset(None, database_clock())

    assert django_mail.outbox == []
    assert not PasswordReset.objects.exists()
    lines = [r for r in caplog.records if r.name == "accounts.password_reset"]
    assert [r.getMessage() for r in lines] == ["password reset asked for no account"]
    assert "nobody" not in "\n".join(f"{r.getMessage()} {vars(r)}" for r in lines)


def test_an_account_nobody_can_log_in_to_gets_nothing(mail_on):
    nobody = User.objects.create_user("nopassword@acme.example", None)

    tasks.send_password_reset(nobody.pk, database_clock())

    assert django_mail.outbox == []
    assert not PasswordReset.objects.exists()


def test_mail_turned_off_before_the_task_sends_nothing(mail_on, bob):
    mail_on.PULSE_EMAIL_HOST = ""

    tasks.send_password_reset(bob.pk, database_clock())

    assert django_mail.outbox == []
    assert not PasswordReset.objects.exists()


def test_a_newer_request_replaces_the_link(mail_on, bob):
    tasks.send_password_reset(bob.pk, database_clock())
    tasks.send_password_reset(bob.pk, database_clock())

    first, second = (token_in(m) for m in django_mail.outbox)
    assert first != second
    assert PasswordReset.objects.get().token_hash == password_reset.token_hash(second)


def test_the_token_is_in_no_log_line(mail_on, bob, caplog):
    caplog.set_level(logging.DEBUG)
    tasks.send_password_reset(bob.pk, database_clock())

    token = token_in(django_mail.outbox[0])
    everything = "\n".join(f"{r.getMessage()} {vars(r)}" for r in caplog.records)
    assert token not in everything
    assert password_reset.token_hash(token) not in everything
    assert EMAIL not in everything


# --- retries -----------------------------------------------------------------------


def failing(monkeypatch, error: Exception) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise error

    monkeypatch.setattr(mail, "deliver", refuse)


def test_an_unavailable_relay_is_retried_on_a_short_schedule_then_given_up(
    mail_on, bob, monkeypatch, caplog
):
    failing(monkeypatch, MailUnavailable("no answer"))

    since = database_clock()
    waits = []
    for attempt in range(3):
        retry = password_reset.send_link(bob.pk, since, attempt)
        assert retry is not None
        waits.append(retry.wait_s)
        since = retry.since
    last = password_reset.send_link(bob.pk, since, 3)

    assert [s <= w <= s * 1.1 for w, s in zip(waits, (30, 60, 120), strict=True)] == [
        True
    ] * 3
    assert last is None
    assert not live_link_exists()
    assert [
        r.getMessage()
        for r in caplog.records
        if r.levelname == "WARNING" and r.name == "accounts.password_reset"
    ] == ["password reset not mailed"]


def test_a_temporary_refusal_is_retried(mail_on, bob, monkeypatch):
    failing(monkeypatch, MailRefused(451, "try later", permanent=False))

    assert password_reset.send_link(bob.pk, database_clock()) is not None


def test_a_permanent_refusal_leaves_no_working_link(mail_on, bob, monkeypatch):
    failing(monkeypatch, MailRefused(550, "no such user", permanent=True))

    assert password_reset.send_link(bob.pk, database_clock()) is None
    assert not live_link_exists()


def test_a_mail_limit_is_waited_out(mail_on, bob, monkeypatch):
    def full(*args: Any) -> None:
        raise MailRateLimited(timedelta(minutes=5))

    monkeypatch.setattr(mail, "reserve", full)

    retry = password_reset.send_link(bob.pk, database_clock())
    assert retry is not None and retry.wait_s == 300


def test_the_task_retries_through_celery_and_ends(mail_on, bob, monkeypatch):
    """Run eagerly, Celery makes each retry at once: the whole schedule, then none."""
    failing(monkeypatch, MailUnavailable("no answer"))
    tried: list[int] = []
    send_link = password_reset.send_link

    def counted(user_id: int | None, since: datetime, attempt: int = 0) -> Any:
        tried.append(attempt)
        return send_link(user_id, since, attempt)

    monkeypatch.setattr(password_reset, "send_link", counted)

    tasks.send_password_reset.apply(args=(bob.pk, database_clock()))

    assert tried == [0, 1, 2, 3]
    assert not live_link_exists()


def test_an_account_that_cannot_log_in_gets_nothing_and_its_line_says_so(
    mail_on, bob, caplog
):
    User.objects.filter(pk=bob.pk).update(password="!")
    caplog.set_level(logging.INFO)

    tasks.send_password_reset(bob.pk, database_clock())

    assert django_mail.outbox == []
    lines = [r for r in caplog.records if r.name == "accounts.password_reset"]
    assert [(r.getMessage(), r.user_id) for r in lines] == [
        ("password reset not sent: the account is gone or cannot log in", bob.pk)
    ]


def test_the_notice_task_retries_through_celery_to_the_end_of_its_schedule(
    mail_on, bob, monkeypatch, caplog
):
    """Each of the schedule's 6 waits is used, then the task ends with a WARNING: no
    retry cap of Celery's cuts it short."""
    AccountEvent.objects.create(
        user=bob, action=AccountEvent.Action.PASSWORD_RESET, at=timezone.now()
    )
    failing(monkeypatch, MailUnavailable("no answer"))
    tried: list[int] = []
    send_notice = password_reset.send_notice

    def counted(user_id: int, attempt: int = 0) -> float | None:
        tried.append(attempt)
        return send_notice(user_id, attempt)

    monkeypatch.setattr(password_reset, "send_notice", counted)
    caplog.set_level(logging.INFO)

    result = tasks.send_password_notice.apply(args=(bob.pk,))

    assert result.successful(), result.result
    assert tried == list(range(len(mailing.NOTICE_MAIL_DELAYS_S) + 1))
    assert "password notice not mailed" in [r.getMessage() for r in caplog.records]


# --- copies of a message -------------------------------------------------------------
# The broker hands a message out again once a worker has held it for an hour.


def test_a_copy_of_a_sent_mails_message_sends_nothing_and_its_link_works(mail_on, bob):
    asked_at = database_clock()
    tasks.send_password_reset(bob.pk, asked_at)

    tasks.send_password_reset(bob.pk, asked_at)

    (message,) = django_mail.outbox
    stored = PasswordReset.objects.get()
    assert stored.token_hash == password_reset.token_hash(token_in(message))


def test_a_copy_after_a_crash_between_sending_and_recording_keeps_the_link(
    mail_on, bob, monkeypatch
):
    asked_at = database_clock()

    def killed(*args: Any) -> None:
        raise SystemExit

    with monkeypatch.context() as crash:
        crash.setattr(mail, "record", killed)
        with pytest.raises(SystemExit):
            tasks.send_password_reset(bob.pk, asked_at)
    tasks.send_password_reset(bob.pk, asked_at)

    (message,) = django_mail.outbox
    stored = PasswordReset.objects.get()
    assert stored.token_hash == password_reset.token_hash(token_in(message))


def test_a_copy_after_the_link_was_used_mails_no_new_one(mail_on, bob, monkeypatch):
    monkeypatch.setattr(tasks.send_password_notice, "delay", lambda *args: None)
    asked_at = database_clock()
    tasks.send_password_reset(bob.pk, asked_at)
    password_reset.confirm(token_in(django_mail.outbox[0]), PASSWORD + " no more")

    tasks.send_password_reset(bob.pk, asked_at)

    assert len(django_mail.outbox) == 1
    assert not PasswordReset.objects.exists()


def test_a_copy_after_a_permanent_refusal_reaches_the_relay_no_more(
    mail_on, bob, monkeypatch
):
    asked_at = database_clock()
    with monkeypatch.context() as refusing:
        failing(refusing, MailRefused(550, "no such user", permanent=True))
        assert password_reset.send_link(bob.pk, asked_at) is None

    assert password_reset.send_link(bob.pk, asked_at) is None

    assert django_mail.outbox == []


def test_a_copy_after_the_schedule_is_spent_starts_no_new_one(
    mail_on, bob, monkeypatch
):
    since = database_clock()
    turns = []
    with monkeypatch.context() as down:
        failing(down, MailUnavailable("no answer"))
        for attempt in range(len(password_reset.RESET_MAIL_DELAYS_S) + 1):
            turns.append((since, attempt))
            retry = password_reset.send_link(bob.pk, since, attempt)
            since = retry.since if retry else since
    assert retry is None

    copies = [password_reset.send_link(bob.pk, *turn) for turn in turns]

    assert copies == [None] * 4
    assert django_mail.outbox == []
    tasks.send_password_reset(bob.pk, database_clock())
    assert len(django_mail.outbox) == 1


def test_a_copy_after_the_failed_links_row_is_cleaned_up_mails_nothing(mail_on, bob):
    """The nightly clean-up deletes the row a copy is told by: from then on the
    message itself is too old."""
    ended = database_clock() - password_reset.EXPIRED_RESET_KEPT
    asked_at = ended - timedelta(seconds=1)
    PasswordReset.objects.create(
        user=bob, token_hash="0" * 64, created_at=ended, expires_at=ended
    )
    assert password_reset.delete_expired() == 1

    tasks.send_password_reset(bob.pk, asked_at)

    assert django_mail.outbox == []


def test_a_message_without_the_time_is_mailed_and_its_retry_carries_one(
    mail_on, bob, monkeypatch, published
):
    """One queued by a release whose message is the account's id alone."""
    with monkeypatch.context() as down:
        failing(down, MailUnavailable("no answer"))
        as_the_worker(tasks.send_password_reset, "public", bob.pk)
    (message,) = published
    user_id, since = json.loads(json.dumps(message.args))
    assert since == PasswordReset.objects.get().created_at

    for _ in range(2):
        as_the_worker(tasks.send_password_reset, "public", user_id, since)

    (mailed,) = django_mail.outbox
    stored = PasswordReset.objects.get()
    assert stored.token_hash == password_reset.token_hash(token_in(mailed))


def test_a_copy_and_a_late_retry_leave_a_newer_requests_link(mail_on, bob, monkeypatch):
    asked_at = database_clock()
    with monkeypatch.context() as down:
        failing(down, MailUnavailable("no answer"))
        retry = password_reset.send_link(bob.pk, asked_at)
    assert retry is not None
    tasks.send_password_reset(bob.pk, database_clock())

    assert password_reset.send_link(bob.pk, asked_at) is None
    assert password_reset.send_link(bob.pk, retry.since, 1) is None

    (message,) = django_mail.outbox
    stored = PasswordReset.objects.get()
    assert stored.token_hash == password_reset.token_hash(token_in(message))


def test_two_requests_waiting_together_are_answered_by_one_mail(mail_on, bob):
    first, second = database_clock(), database_clock()

    tasks.send_password_reset(bob.pk, first)
    tasks.send_password_reset(bob.pk, second)

    (message,) = django_mail.outbox
    stored = PasswordReset.objects.get()
    assert stored.token_hash == password_reset.token_hash(token_in(message))


def test_a_retry_mails_a_link_once_whatever_copies_follow(
    mail_on, bob, monkeypatch, published
):
    """Through the message as Celery sends it, its time included."""
    asked_at = database_clock()
    with monkeypatch.context() as down:
        failing(down, MailUnavailable("no answer"))
        as_the_worker(tasks.send_password_reset, "public", bob.pk, asked_at)
    (message,) = published
    user_id, since = json.loads(json.dumps(message.args))

    for _ in range(2):
        as_the_worker(tasks.send_password_reset, "public", user_id, since)
        as_the_worker(tasks.send_password_reset, "public", bob.pk, asked_at)

    (mailed,) = django_mail.outbox
    stored = PasswordReset.objects.get()
    assert stored.token_hash == password_reset.token_hash(token_in(mailed))
