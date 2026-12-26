"""Outgoing mail through the one SMTP relay the operator configures (docs/adr/0045).

`send` is how Pulse mails anyone: from a task, never in a request or inside the
caller's transaction. It reserves a slot under the installation's and the
organization's limits, hands the message to `transport`, and records the outcome
without the address or the content. `transport` sends one plain-text message, one
connection each, and tells a final refusal from a temporary one; nothing passed in
can add a header. The timeout is smtplib's: it bounds each step of the
conversation, not the whole of it.
"""

import email.policy
import logging
import random
import re
import smtplib
import ssl
import unicodedata
import uuid
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.utils import parseaddr
from typing import Any

from celery import Task
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage, mailers, make_msgid
from django.core.mail.backends.smtp import EmailBackend
from django.core.validators import validate_email
from django.db import (
    DatabaseError,
    InternalError,
    OperationalError,
    connection,
    transaction,
)
from django.db.models import QuerySet
from django.utils import timezone

from core.db import (
    again_if_lost,
    database_clock,
    delete_in_parts,
    idled_too_long,
    lock_not_granted,
    time_out_idling,
    time_out_lock_waits,
    timed_out,
)
from core.middleware import serving_request
from core.models import MailKind, MailResult, OutgoingMail
from orgs.limits import limits_of
from orgs.models import Organization
from orgs.tenancy import current_schema, in_organization

log = logging.getLogger(__name__)

# Control characters and the Unicode line and paragraph separators: any of them in a
# header could start a new one.
LINE_BREAKING = frozenset({"Cc", "Zl", "Zp"})
HEADER_NAME = re.compile(r"[A-Za-z0-9-]{1,64}")
# Set by Pulse alone: the sender, the recipients, the message's identity and its
# encoding.
RESERVED_HEADERS = frozenset(
    {
        "from",
        "to",
        "cc",
        "bcc",
        "sender",
        "reply-to",
        "return-path",
        "message-id",
        "date",
        "subject",
        "mime-version",
    }
)
REPLY_CHARS_SHOWN = 200
# Taken around every reservation, by nothing else.
MAIL_LOCK = 7_011_987
# How long a reservation waits for the lock before the relay counts as unavailable.
LOCK_WAIT_MS = 2000
# How long a worker that stopped (frozen, cut off) keeps the lock. Shorter than a
# delivery's first retry, which so finds it free (docs/adr/0045).
LOCK_IDLE_MS = 5000
# After a statement timed out: as the first retry of every mail's schedule.
STUCK_RETRY_S = 30
OUTGOING_MAIL_KEPT = timedelta(days=30)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
# smtplib's timeout, per read, for a task's message (ADR 0045, D8).
MAIL_TIMEOUT_S = 10
# A mail task's whole attempt, the relay's slowness included: the timeout above
# bounds each read only.
MAIL_SOFT_TIME_LIMIT_S = 50
MAIL_TIME_LIMIT_S = 60
RETRY_JITTER = 0.1
_rng = random.Random()


class MailError(Exception):
    """A message that was not sent."""


class MailOff(MailError):
    """PULSE_EMAIL_HOST is blank."""


class MailRefused(MailError):
    """The relay answered no. Permanent only when it refused the recipient for good.
    `at_recipient`: once the relay had the recipient (RCPT, DATA)."""

    def __init__(
        self, code: int, text: str, *, permanent: bool, at_recipient: bool = False
    ) -> None:
        super().__init__(f"the relay refused: {code} {text}")
        self.code = code
        self.text = text
        self.permanent = permanent
        self.at_recipient = at_recipient


class MailUnavailable(MailError):
    """No answer from the relay: it could not be reached, did not answer in time,
    or the connection could not be secured.
    `at_recipient`: once the relay had the recipient (RCPT, DATA)."""

    def __init__(self, *args: object, at_recipient: bool = False) -> None:
        super().__init__(*args)
        self.at_recipient = at_recipient


class MailLimitsBusy(MailUnavailable):
    """The limits' lock was not free, or the database did not finish the reservation
    (the lock lost after LOCK_IDLE_MS, the connection lost), so the relay was never
    asked."""


class AtRecipient(Exception):
    """What smtplib or the socket raised once the relay had the recipient."""


class MailRateLimited(MailError):
    """Over the installation's limit a minute or the organization's an hour."""

    def __init__(self, retry_after: timedelta) -> None:
        super().__init__(f"over a mail limit: a slot frees in {retry_after}")
        self.retry_after = retry_after


class NoLoginOffered(smtplib.SMTPNotSupportedError):
    """The relay offers no AUTH, and Pulse has a login to give it."""


@dataclass(frozen=True)
class SentMail:
    message_id: str
    # The relay's answer to the message; None when no relay was involved (tests).
    reply_code: int | None
    reply_text: str | None


class SMTPBackend(EmailBackend):
    """Django's SMTP backend, keeping the relay's answer to the message, which
    Django's drops. One message per connection."""

    last_reply: tuple[int, str] | None = None
    _partial_connection: smtplib.SMTP | None

    def send_messages(self, email_messages: Sequence[EmailMessage]) -> int:
        (message,) = email_messages
        with self._lock:
            try:
                self.open()
                self.last_reply = self._converse(message)
            finally:
                self._hang_up()
        return 1

    def open(self) -> bool | None:
        try:
            return super().open()
        except smtplib.SMTPNotSupportedError as exc:
            # smtplib raises this for a missing STARTTLS and a missing AUTH alike;
            # only login can raise it once the socket is TLS, or with STARTTLS off.
            socket = getattr(self._partial_connection, "sock", None)
            if not self.use_tls or isinstance(socket, ssl.SSLSocket):
                raise NoLoginOffered(str(exc)) from exc
            raise

    def _converse(self, message: EmailMessage) -> tuple[int, str]:
        """smtplib's sendmail, for one recipient, returning the answer to DATA."""
        smtp = self.connection
        assert smtp is not None
        sender = self.prep_address(message.from_email)
        (recipient,) = [self.prep_address(r) for r in message.recipients()]
        smtp.ehlo_or_helo_if_needed()
        code, text = smtp.mail(sender)
        if code != 250:
            raise smtplib.SMTPSenderRefused(code, text, sender)
        try:
            code, text = smtp.rcpt(recipient)
            if code not in (250, 251):
                raise smtplib.SMTPRecipientsRefused({recipient: (code, text)})
            content = message.message(policy=email.policy.SMTP).as_bytes()
            code, text = smtp.data(content)
            if code != 250:
                raise smtplib.SMTPDataError(code, text)
        except OSError as exc:
            raise AtRecipient() from exc
        return code, text.decode(errors="replace")

    def _hang_up(self) -> None:
        """QUIT, or just close: the outcome is already decided."""
        for smtp in (self._partial_connection, self.connection):
            if smtp is None:
                continue
            try:
                smtp.quit()
            except OSError:
                smtp.close()
        self._partial_connection = None
        self.connection = None


def breaks_lines(value: str) -> bool:
    return any(unicodedata.category(c) in LINE_BREAKING for c in value)


def one_line(value: str) -> str:
    """Every control character and line or paragraph separator becomes a space."""
    return "".join(
        " " if unicodedata.category(c) in LINE_BREAKING else c for c in value
    )


def sender_address(value: str) -> str | None:
    """The address in a sender (`Name <alerts@example.com>` or `alerts@example.com`),
    or None when the value is not exactly one valid address."""
    if breaks_lines(value):
        return None
    _, address = parseaddr(value, strict=True)
    try:
        validate_email(address)
    except ValidationError:
        return None
    return address


def send(
    to: str,
    subject: str,
    body: str,
    *,
    kind: MailKind,
    organization: Organization | None,
    headers: Mapping[str, str] | None = None,
    message_id: uuid.UUID | None = None,
    timeout: float,
) -> SentMail:
    """Send one message for `organization` (None: for the installation, from public
    only), within the limits, and record what happened. At least once: a message
    the relay accepted is sent again if its task dies before the caller knows and is
    retried; with the same `message_id`, the repeat has the same Message-ID."""
    refuse_in_a_request()
    require_mail_on()
    message = message_for(to, subject, body, headers, message_id)
    if in_organization() and (
        organization is None or organization.schema_name != current_schema()
    ):
        raise ValueError(
            f"in {current_schema()}, mail is sent for that organization only"
        )
    row = reserve(kind, organization, recipient_domain(to))
    try:
        sent = deliver(message, timeout=timeout, kind=kind)
    except MailRefused as exc:
        final = (
            MailResult.REFUSED_PERMANENT
            if exc.permanent
            else MailResult.REFUSED_TEMPORARY
        )
        record(row, final, exc.code)
        raise
    except MailUnavailable:
        record(row, MailResult.UNAVAILABLE, None)
        raise
    record(row, MailResult.SENT, sent.reply_code)
    return sent


def reserve(
    kind: MailKind, organization: Organization | None, domain: str
) -> OutgoingMail:
    """A `sending` row, if both limits have room; otherwise a `rate_limited` one and
    MailRateLimited. Under MAIL_LOCK, so no two workers take the same last slot.
    Durable: inside the caller's transaction it would hold the lock until that
    commits, so it refuses to run there."""
    try:
        with transaction.atomic(durable=True):
            time_out_lock_waits(connection, LOCK_WAIT_MS, transaction_only=True)
            time_out_idling(connection, LOCK_IDLE_MS)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(%s)", [MAIL_LOCK])
            wait = wait_for_a_slot(database_clock(), organization)
            row = OutgoingMail.objects.create(
                kind=kind,
                organization=organization,
                recipient_domain=domain,
                result=MailResult.SENDING if wait is None else MailResult.RATE_LIMITED,
            )
    except (OperationalError, InternalError) as exc:
        if isinstance(exc, InternalError) and not idled_too_long(exc):
            raise
        why = (
            "the limits' lock was busy"
            if lock_not_granted(exc)
            else "the database did not finish the reservation"
        )
        log.warning(
            "mail held back: %s",
            why,
            extra={"kind": kind, "error": type(exc.__cause__ or exc).__name__},
        )
        raise MailLimitsBusy(why) from exc
    if wait is not None:
        log.warning(
            "mail held back: over a limit",
            extra={
                "kind": kind,
                "recipient_domain": domain,
                "retry_after_s": wait.total_seconds(),
            },
        )
        raise MailRateLimited(wait)
    return row


def wait_for_a_slot(
    now: datetime, organization: Organization | None, *, ahead: int = 0
) -> timedelta | None:
    """How long until both limits have room again, once `ahead` other messages have
    taken theirs; None when they have it now."""
    waits = [
        wait_in(
            OutgoingMail.objects.all(),
            settings.PULSE_EMAIL_MAX_PER_MINUTE,
            MINUTE,
            now,
            ahead,
        )
    ]
    if organization is not None:
        waits.append(
            wait_in(
                OutgoingMail.objects.filter(organization=organization),
                limits_of(organization).emails_per_hour,
                HOUR,
                now,
                ahead,
            )
        )
    full = [wait for wait in waits if wait is not None]
    return max(full) if full else None


def wait_in(
    rows: QuerySet[OutgoingMail],
    limit: int,
    window: timedelta,
    now: datetime,
    ahead: int = 0,
) -> timedelta | None:
    """Messages held back never count: retrying callers cannot keep a limit closed.
    Full, it has room again when its limit-th newest message leaves the window, and
    for one behind `ahead` others when as many more have left; a place they take
    frees again a window later."""
    if limit < 1:
        return window
    counted = rows.filter(created_at__gt=now - window).exclude(
        result=MailResult.RATE_LIMITED
    )
    newest = counted.order_by("-created_at").values_list("created_at", flat=True)
    windows, place = divmod(ahead, limit)
    for edge in newest[limit - 1 - place : limit - place]:
        return max(edge + (windows + 1) * window - now, timedelta(seconds=1))
    return windows * window or None


def record(row: OutgoingMail, result: MailResult, code: int | None) -> None:
    """The relay's answer stands whether or not the database takes it: the row then
    stays `sending`, which counts as sent."""
    if code is not None and not 200 <= code <= 599:
        code = None  # smtplib's -1, or a relay outside the protocol
    rows = OutgoingMail.objects.filter(pk=row.pk)
    try:
        again_if_lost(
            connection, lambda: rows.update(result=result, reply_code=code), [0]
        )
    except OperationalError as exc:
        log.warning(
            "mail result not recorded",
            extra={
                "kind": row.kind,
                "result": result,
                "error": type(exc.__cause__ or exc).__name__,
            },
        )


def delete_old(now: datetime | None = None) -> int:
    now = now or timezone.now()
    deleted = delete_in_parts(
        OutgoingMail.objects.filter(created_at__lt=now - OUTGOING_MAIL_KEPT)
    )
    log.info("deleted %d outgoing mail records", deleted)
    return deleted


def recipient_domain(to: str) -> str:
    return to.rpartition("@")[2].lower()


def transport(
    to: str,
    subject: str,
    body: str,
    *,
    headers: Mapping[str, str] | None = None,
    message_id: uuid.UUID | None = None,
    timeout: float,
    kind: str = "test",
) -> SentMail:
    """Send one message now, unrecorded and outside every limit: the operator's test
    message. Everything else goes through `send`."""
    refuse_in_a_request()
    require_mail_on()
    message = message_for(to, subject, body, headers, message_id)
    return deliver(message, timeout=timeout, kind=kind)


def refuse_in_a_request() -> None:
    if serving_request.get():
        raise RuntimeError("mail is never sent while serving a request: queue a task")


def retry_delay(
    attempt: int,
    delays: Sequence[float],
    retry_after: timedelta | None = None,
    rng: random.Random = _rng,
) -> float | None:
    """Seconds to wait after failed attempt `attempt` (0 for the first): its delay in
    the schedule plus up to a tenth of it, so messages that failed together do not
    retry together; at least `retry_after`, the wait a mail limit asked for. None
    once the schedule is spent."""
    if attempt >= len(delays):
        return None
    delay = delays[attempt] * (1 + rng.uniform(0, RETRY_JITTER))
    if retry_after is not None:
        delay = max(delay, retry_after.total_seconds())
    return delay


@contextmanager
def again_if_stuck(task: Task[Any, Any]) -> Iterator[None]:
    """A statement of a mail's task that ran into the worker's timeout, behind a lock,
    is a reason to try again, as a relay that does not answer is. The message goes
    twice if the task's own statement after it is the one: at least once, as send()."""
    try:
        yield
    except DatabaseError as exc:
        if not timed_out(exc):
            raise
        raise task.retry(exc=exc, countdown=STUCK_RETRY_S) from exc


def mail_on() -> bool:
    return bool(settings.PULSE_EMAIL_HOST)


def link(path: str, token: str) -> str:
    """A link on PULSE_PUBLIC_URL with the token in its fragment, which browsers
    never send to a server, so no access log on the way holds it."""
    return f"{settings.PULSE_PUBLIC_URL.rstrip('/')}{path}#token={token}"


def require_mail_on() -> None:
    if not mail_on():
        raise MailOff("mail is off: PULSE_EMAIL_HOST is empty")


def message_id_of(message_id: uuid.UUID) -> str:
    """The Message-ID made from a caller's id, at the sender's domain."""
    return f"<{message_id}@{_sender_domain()}>"


def _sender_domain() -> str:
    return (sender_address(settings.PULSE_EMAIL_FROM) or "").rpartition("@")[2]


def message_for(
    to: str,
    subject: str,
    body: str,
    headers: Mapping[str, str] | None,
    message_id: uuid.UUID | None = None,
) -> EmailMessage:
    """ValueError for anything but one plain address, or a header Pulse does not let
    a caller set."""
    if breaks_lines(to):
        raise ValueError("the recipient holds a control character or a line break")
    try:
        validate_email(to)
    except ValidationError:
        raise ValueError("the recipient is not one plain address") from None
    extra: dict[str, str] = {}
    for name, value in (headers or {}).items():
        lowered = name.lower()
        if (
            not HEADER_NAME.fullmatch(name)
            or lowered in RESERVED_HEADERS
            or lowered.startswith("content-")
        ):
            raise ValueError(f"Pulse does not let a caller set the header {name!r}")
        extra[name] = one_line(value)
    extra["Message-ID"] = (
        make_msgid(domain=_sender_domain())
        if message_id is None
        else message_id_of(message_id)
    )
    return EmailMessage(
        subject=one_line(subject),
        body=body,
        from_email=settings.PULSE_EMAIL_FROM,
        to=[to],
        headers=extra,
    )


def deliver(message: EmailMessage, *, timeout: float, kind: str) -> SentMail:
    """Hand the message to the relay; log one line, whatever the outcome."""
    (to,) = message.to
    backend = mailers.default
    if isinstance(backend, SMTPBackend):
        backend.timeout = timeout
    about = {
        "message_id": message.extra_headers["Message-ID"],
        "recipient_domain": recipient_domain(to),
        "kind": kind,
    }
    try:
        backend.send_messages([message])
    except Exception as exc:
        failed = failure(exc, to)
        if failed is None:
            raise
        log.log(failed.level, failed.line, extra=about | failed.details)
        if isinstance(failed.error, MailRefused):
            raise failed.error from None  # smtplib's error holds the relay's raw words
        raise failed.error from exc
    code, text = getattr(backend, "last_reply", None) or (None, None)
    log.info("mail sent", extra=about | {"reply_code": code})
    return SentMail(
        about["message_id"], code, None if text is None else shown(text, to)
    )


@dataclass(frozen=True)
class Failure:
    error: MailRefused | MailUnavailable
    level: int
    line: str
    details: dict[str, Any]


def failure(exc: Exception, to: str, *, at_recipient: bool = False) -> Failure | None:
    """The MailError for what smtplib or the socket raised, with its log line; None
    for anything else, which is a bug and goes up as it is."""
    match exc:
        case AtRecipient():
            assert isinstance(exc.__cause__, Exception)
            return failure(exc.__cause__, to, at_recipient=True)
        case smtplib.SMTPRecipientsRefused():
            ((code, text),) = exc.recipients.values()
            return refusal(
                code, text, to, permanent=500 <= code < 600, at_recipient=True
            )
        case smtplib.SMTPSenderRefused() | smtplib.SMTPAuthenticationError():
            failed = refusal(exc.smtp_code, exc.smtp_error, to, permanent=False)
            return Failure(
                failed.error,
                logging.ERROR,
                "mail refused: the relay refused Pulse's login or sender; check "
                "PULSE_EMAIL_USER, PULSE_EMAIL_PASSWORD and PULSE_EMAIL_FROM",
                failed.details,
            )
        case smtplib.SMTPConnectError():
            return unavailable(exc, to, logging.WARNING)
        case smtplib.SMTPResponseException():
            return refusal(
                exc.smtp_code,
                exc.smtp_error,
                to,
                permanent=False,
                at_recipient=at_recipient,
            )
        case NoLoginOffered():
            return unavailable(
                exc,
                to,
                logging.ERROR,
                "the relay offers no login; check PULSE_EMAIL_HOST and "
                "PULSE_EMAIL_PORT, or leave PULSE_EMAIL_USER and PULSE_EMAIL_PASSWORD "
                "blank",
            )
        case smtplib.SMTPNotSupportedError() | ssl.SSLError() if not at_recipient:
            return unavailable(exc, to, logging.ERROR, "no secure connection")
        case OSError():
            return unavailable(exc, to, logging.WARNING, at_recipient=at_recipient)
    return None


def refusal(
    code: int,
    text: bytes | str,
    to: str,
    *,
    permanent: bool,
    at_recipient: bool = False,
) -> Failure:
    raw = text.decode(errors="replace") if isinstance(text, bytes) else text
    error = MailRefused(
        code, shown(raw, to), permanent=permanent, at_recipient=at_recipient
    )
    return Failure(
        error,
        logging.WARNING,
        "mail refused",
        {
            "reply_code": code,
            "reply_text": error.text,
            "permanent": permanent,
            "at_recipient": at_recipient,
        },
    )


def unavailable(
    exc: Exception, to: str, level: int, why: str = "", *, at_recipient: bool = False
) -> Failure:
    detail = shown(str(exc), to)
    line = f"mail relay unavailable: {why}" if why else "mail relay unavailable"
    return Failure(
        MailUnavailable(
            f"{line}: {type(exc).__name__} {detail}", at_recipient=at_recipient
        ),
        level,
        line,
        {"error": type(exc).__name__, "detail": detail, "at_recipient": at_recipient},
    )


# Anything shaped like an address, in any script: a relay may echo the recipient in
# its ASCII (punycode) form, or name another address it forwards to.
ADDRESS = re.compile(r"[^\s<>()\[\],;:\"']+@[^\s<>()\[\],;:\"']+")


def shown(text: str, to: str) -> str:
    """The relay's words, fit for a log line: one line, at most REPLY_CHARS_SHOWN
    characters, without any address or Pulse's login. The login only where it stands
    alone: a short one would cut words apart."""
    text = ADDRESS.sub("[...]", text)
    for secret in (to, settings.PULSE_EMAIL_PASSWORD):
        if secret:
            text = re.sub(re.escape(secret), "[...]", text, flags=re.IGNORECASE)
    if user := settings.PULSE_EMAIL_USER:
        alone = rf"(?<![A-Za-z0-9]){re.escape(user)}(?![A-Za-z0-9])"
        text = re.sub(alone, "[...]", text, flags=re.IGNORECASE)
    return one_line(text)[:REPLY_CHARS_SHOWN]
