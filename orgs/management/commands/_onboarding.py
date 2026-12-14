"""What the onboarding commands share: who runs them, and how a refusal reads."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC
from typing import Any

from django.core.management.base import CommandError

from accounts.management.commands._operator import operator, ran_by
from core.errors import DomainError
from orgs.errors import OrganizationsBusy, TemplateNotReady
from orgs.invites import NewInvite
from orgs.onboarding import Operator


def who(options: dict[str, Any]) -> Operator:
    login = ran_by(options["ran_by"])
    return {"operator": operator(options["operator"], login), "ran_by": login}


@contextmanager
def refusals() -> Iterator[None]:
    """A refusal is one line and exit status 1; nothing was changed."""
    try:
        yield
    except OrganizationsBusy as exc:
        raise CommandError("Organizations are busy: run it again.") from exc
    except TemplateNotReady as exc:
        raise CommandError(
            f"The template schema is not ready, nothing was made: {exc.detail}."
        ) from exc
    except DomainError as exc:
        raise CommandError(str(exc)) from exc


def write_invitation(write: Callable[[str], Any], new: NewInvite) -> None:
    """The token alone on the last line: scripts read it there (docs/adr/0049).
    When Pulse sends mail, the owner gets it by mail and no line holds it."""
    until = new.invite.expires_at.astimezone(UTC)
    valid = f"Owner invitation for {new.invite.email}, valid until {until:%Y-%m-%d %H:%M} UTC"
    if new.token is None:
        write(f"{valid}, sent by mail.")
        return
    write(f"{valid}, shown once:")
    write(new.token)
