"""The checks run once when the API, the worker or beat starts (docs/adr/0032): the
settings, then what Pulse needs of the database (docs/adr/0059).

Safe to import before Django is set up: config/wsgi.py and config/celery.py do.
"""

import logging

from django.core.checks import WARNING, CheckMessage, run_checks
from django.core.exceptions import ImproperlyConfigured
from django.db import connections

logger = logging.getLogger(__name__)

# The tag core/system_checks.py registers its checks under. Configuration only:
# Django's model, URL and database checks stay with `manage.py check`.
SETTINGS_TAG = "pulse_settings"
# Checks that read the database: run at start after the settings, and by
# `manage.py check --database default`; a check under it answers a warning, not an
# error, when the database does not answer.
DATABASE_TAG = "pulse_database"


def check_settings_at_start() -> None:
    """Log each lesser message at its level; raise ImproperlyConfigured with every error's."""
    _report(
        run_checks(tags=[SETTINGS_TAG]),
        "Pulse's settings are out of their bounds",
        "settings checked at start",
    )


def check_database_at_start() -> None:
    """As check_settings_at_start, for the checks that read the database."""
    try:
        messages = run_checks(tags=[DATABASE_TAG], databases=["default"])
    finally:
        # Before the worker forks its children, which must not share the socket.
        connections.close_all()
    _report(
        messages,
        "Pulse's database is not safe to serve",
        "database checked at start",
    )


def _report(messages: list[CheckMessage], problem: str, done: str) -> None:
    messages = [m for m in messages if not m.is_silenced()]
    errors = [m for m in messages if m.is_serious()]
    others = [m for m in messages if not m.is_serious()]
    for message in others:
        # Check levels are the logging module's (checks.WARNING == logging.WARNING).
        logger.log(message.level, "%s", message)
    if errors:
        raise ImproperlyConfigured(f"{problem}:\n" + "\n".join(str(e) for e in errors))
    warnings = sum(m.level >= WARNING for m in others)
    logger.info(done, extra={"warnings": warnings})
