"""An invite's mail (docs/adr/0050): one attempt for one round of an invite. The
token is made here, under the organization's lock, and only its hash is stored.
An attempt moves the invite to the next round as it starts, and so does a resend: a
message for an older round, a copy of one already run included, does nothing."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import DatabaseError, transaction
from django.utils import timezone

from core.db import timed_out
from core.mail import (
    MAIL_TIMEOUT_S,
    MailOff,
    MailRateLimited,
    MailRefused,
    MailUnavailable,
    link,
    mail_on,
    one_line,
    retry_delay,
    send,
)
from core.models import MailKind

from . import members
from .invites import new_token, token_hash
from .models import Invite, InviteMailStatus, Membership, Organization
from .tenancy import current_schema

INVITE_MAIL_DELAYS_S: Sequence[float] = (30, 60, 120, 240, 480, 900)

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Minted:
    organization: Organization
    email: str
    role: str
    inviter: str | None
    expires_at: datetime
    token: str = field(repr=False)


def attempt(invite_id: int, mail_round: int, tries: int = 0) -> float | None:
    """One attempt at the invite's mail for round `mail_round`. Seconds until the next
    attempt, which is for round `mail_round + 1`, or None when there is none to make.
    A statement timeout before the round moved is raised, unless this was the last try."""
    lines = {"invite_id": invite_id, "mail_round": mail_round}
    try:
        minted = _mint(invite_id, mail_round)
    except DatabaseError as exc:
        if not timed_out(exc) or retry_delay(tries, INVITE_MAIL_DELAYS_S) is not None:
            raise
        _record(invite_id, mail_round, InviteMailStatus.NOT_SENT)
        log.error("invite mail not sent", extra=lines)
        return None
    if minted is None:
        return None
    mail_round += 1
    lines = {"invite_id": invite_id, "mail_round": mail_round}
    try:
        send(
            minted.email,
            f"[Pulse] {minted.organization.name} invited you",
            _body(minted),
            kind=MailKind.INVITE,
            organization=minted.organization,
            timeout=MAIL_TIMEOUT_S,
        )
    except MailOff:
        _record(invite_id, mail_round, InviteMailStatus.NOT_SENT)
        log.info("invite mail not sent: mail is off", extra=lines)
        return None
    except MailRefused as exc:
        if exc.permanent:
            _record(invite_id, mail_round, InviteMailStatus.REFUSED)
            log.warning("invite mail refused", extra=lines)
            return None
        wait = retry_delay(tries, INVITE_MAIL_DELAYS_S)
    except MailRateLimited as exc:
        wait = retry_delay(tries, INVITE_MAIL_DELAYS_S, exc.retry_after)
    except MailUnavailable, SoftTimeLimitExceeded:
        wait = retry_delay(tries, INVITE_MAIL_DELAYS_S)
    else:
        _record(invite_id, mail_round, InviteMailStatus.SENT)
        log.info("invite mailed", extra=lines)
        return None
    if wait is None:
        _record(invite_id, mail_round, InviteMailStatus.NOT_SENT)
        log.error("invite mail not sent", extra=lines)
    return wait


def _mint(invite_id: int, mail_round: int) -> Minted | None:
    """A new token for a pending invite of this schema's organization whose round is
    still `mail_round`, its hash stored and the round moved on in one commit, so one
    message of a round mints once; None, and nothing written, otherwise. Mail off
    now: the invite is marked not_sent, and an earlier attempt's token stops working."""
    now = timezone.now()
    with transaction.atomic():
        org_id = (
            Invite.objects.filter(pk=invite_id)
            .values_list("organization_id", flat=True)
            .first()
        )
        if org_id is None:
            return None
        org = members.lock_organization(org_id)
        invite = (
            Invite.objects.pending(now)
            .select_for_update(of=("self",))
            .select_related("created_by")
            .filter(pk=invite_id, organization=org, mail_round=mail_round)
            .first()
        )
        if invite is None or org.schema_name != current_schema():
            log.info(
                "invite mail not sent: the invite changed",
                extra={"invite_id": invite_id, "mail_round": mail_round},
            )
            return None
        if not mail_on():
            Invite.objects.filter(pk=invite.pk).update(
                mail_status=InviteMailStatus.NOT_SENT, token_hash=None
            )
            return None
        token = new_token()
        Invite.objects.filter(pk=invite.pk).update(
            token_hash=token_hash(token), mail_round=mail_round + 1
        )
    inviter = invite.created_by.email if invite.created_by else None
    return Minted(org, invite.email, invite.role, inviter, invite.expires_at, token)


def _record(invite_id: int, mail_round: int, status: InviteMailStatus) -> None:
    """The round's outcome; when no mail went, no token of it works. A newer round
    is left as it is."""
    changes: dict[str, object] = {"mail_status": status}
    if status != InviteMailStatus.SENT:
        changes["token_hash"] = None
    Invite.objects.filter(pk=invite_id, mail_round=mail_round).update(**changes)


def _body(minted: Minted) -> str:
    url = settings.PULSE_PUBLIC_URL.rstrip("/")
    # A name set at sign-up may hold line breaks: one line, so it adds none.
    name = " ".join(one_line(minted.organization.name).split())
    who = minted.inviter or (
        "Whoever runs Pulse"
        if minted.role == Membership.Role.OWNER
        else "An owner or admin"
    )
    return (
        f"{who} invited you to {name} on Pulse, as "
        f"{minted.role}.\n\n"
        f"Accept: {link('/invites/accept', minted.token)}\n\n"
        "It works once, for this address only, until "
        f"{minted.expires_at:%Y-%m-%d %H:%M} UTC. If you did not expect it, ignore "
        "this message.\n\n"
        'Through the API, with the part of the link after "token=":\n'
        f"- No Pulse account yet: POST {url}/signup with your email, a password and "
        '"invite_token".\n'
        f'- An account already: log in, then POST {url}/invites/accept with "token".\n'
    )
