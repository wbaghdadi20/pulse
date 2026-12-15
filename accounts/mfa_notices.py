"""The mails telling a person their second factor changed (docs/adr/0056-mfa.md, D9).
Each names its account event, so the task reads what happened and when; none holds a
code, a secret or a link."""

import logging

from core.mail import mail_on
from core.models import MailKind
from orgs import tenancy

from . import mailing
from .models import AccountEvent

log = logging.getLogger(__name__)

NOTICES: dict[AccountEvent.Action, tuple[str, str]] = {
    AccountEvent.Action.MFA_ENROLLED: (
        "[Pulse] A second factor was set up for your account",
        "A second factor was set up for your Pulse account, with new recovery codes",
    ),
    AccountEvent.Action.MFA_REPLACED: (
        "[Pulse] The second factor of your account moved to a new app",
        "The second factor of your Pulse account moved to a new authenticator app, "
        "with new recovery codes; the old app's codes and the old recovery codes "
        "work no more, and its other sessions confirm with a code again",
    ),
    AccountEvent.Action.MFA_REMOVED: (
        "[Pulse] The second factor of your account was removed",
        "The second factor of your Pulse account was removed, with its recovery "
        "codes, and its other sessions were ended",
    ),
    AccountEvent.Action.MFA_RECOVERY_CODE_USED: (
        "[Pulse] A recovery code of your account was used",
        "A recovery code of your Pulse account was used in place of a code from "
        "your app; it works no more",
    ),
    AccountEvent.Action.MFA_RESET_BY_OPERATOR: (
        "[Pulse] The second factor of your account was reset",
        "The second factor of your Pulse account was reset by whoever runs Pulse "
        "for you, and every session of the account was ended",
    ),
}
NOT_YOU = "If it was not you, contact whoever runs Pulse for you.\n"


def queue(event: AccountEvent) -> None:
    """The event's notice, sent once the change commits."""
    from .tasks import send_mfa_notice

    tenancy.on_commit(lambda: send_mfa_notice.delay(event.pk))


def send(event_id: int, attempt: int = 0) -> float | None:
    """One attempt at the event's notice. Seconds until the next attempt, or None."""
    if not mail_on():
        return None
    found = (
        AccountEvent.objects.filter(pk=event_id, action__in=NOTICES)
        .values_list("user__email", "action", "at")
        .first()
    )
    if found is None:
        log.info("second factor notice for an event gone", extra={"event_id": event_id})
        return None
    email, action, at = found
    subject, happened = NOTICES[AccountEvent.Action(action)]
    body = f"{happened}, at {at:%Y-%m-%d %H:%M} UTC.\n\n{NOT_YOU}"
    wait = mailing.attempt(
        email,
        subject,
        body,
        MailKind.ACCOUNT_NOTICE,
        attempt,
        mailing.NOTICE_MAIL_DELAYS_S,
    )
    if wait == 0:
        log.info("second factor notice mailed", extra={"event_id": event_id})
        return None
    if wait is None:
        log.warning("second factor notice not mailed", extra={"event_id": event_id})
    return wait
