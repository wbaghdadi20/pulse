"""Who runs an operator command: the name they give and the login that ran it."""

import getpass
import os

from django.core.management.base import CommandError

NAME_MAX_LENGTH = 100


def one_line(option: str, value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= NAME_MAX_LENGTH or not value.isprintable():
        raise CommandError(f"{option}: 1 to {NAME_MAX_LENGTH} characters, on one line.")
    return value


def ran_by(given: str | None) -> str:
    """The option, else PULSE_RAN_BY (make passes the host's login), else this
    process's user."""
    if given is None:
        given = os.environ.get("PULSE_RAN_BY") or getpass.getuser()
    return one_line("--ran-by", given)
