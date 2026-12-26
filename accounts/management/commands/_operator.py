"""Who runs an operator command: the name they give and the login that ran it."""

import getpass
import os

from django.core.management.base import CommandError, CommandParser

NAME_MAX_LENGTH = 100


def one_line(option: str, value: str) -> str:
    value = value.strip()
    if not 1 <= len(value) <= NAME_MAX_LENGTH or not value.isprintable():
        raise CommandError(f"{option}: 1 to {NAME_MAX_LENGTH} characters, on one line.")
    return value


def shown(stored: str) -> str:
    """Text somebody else chose, in quotes: a line break, a terminal escape or a quote
    in it is printed as its code, so it can forge no part of the output."""
    escaped = "".join(
        c if c.isprintable() else c.encode("unicode_escape").decode()
        for c in stored.replace("\\", r"\\").replace('"', r"\"")
    )
    return f'"{escaped}"'


def ran_by(given: str | None) -> str:
    """The option, else PULSE_RAN_BY (make passes the host's login), else this
    process's user."""
    if given is None:
        given = os.environ.get("PULSE_RAN_BY") or getpass.getuser()
    return one_line("--ran-by", given)


def operator(given: str | None, login: str) -> str:
    """The option, else PULSE_OPERATOR (make passes OPERATOR=), else the login."""
    if given is None:
        given = os.environ.get("PULSE_OPERATOR", "").strip() or login
    return one_line("--operator", given)


def add_operator_options(parser: CommandParser) -> None:
    parser.add_argument(
        "--operator",
        help="Your name, for the operator log; by default PULSE_OPERATOR, "
        "else the login.",
    )
    parser.add_argument(
        "--ran-by",
        help="The login that ran it; by default PULSE_RAN_BY, else this "
        "process's user.",
    )
