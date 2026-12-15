"""The settings checks run once when the API, the worker or beat starts (docs/adr/0032).

Safe to import before Django is set up: config/wsgi.py and config/celery.py do.
"""

import logging

from django.core.checks import WARNING, run_checks
from django.core.exceptions import ImproperlyConfigured

logger = logging.getLogger(__name__)

# The tag core/system_checks.py registers its checks under. Configuration only:
# Django's model, URL and database checks stay with `manage.py check`.
SETTINGS_TAG = "pulse_settings"


def check_settings_at_start() -> None:
    """Log each lesser message at its level; raise ImproperlyConfigured with every error's."""
    messages = [m for m in run_checks(tags=[SETTINGS_TAG]) if not m.is_silenced()]
    errors = [m for m in messages if m.is_serious()]
    others = [m for m in messages if not m.is_serious()]
    for message in others:
        # Check levels are the logging module's (checks.WARNING == logging.WARNING).
        logger.log(message.level, "%s", message)
    if errors:
        raise ImproperlyConfigured(
            "Pulse's settings are out of their bounds:\n"
            + "\n".join(str(e) for e in errors)
        )
    warnings = sum(m.level >= WARNING for m in others)
    logger.info("settings checked at start", extra={"warnings": warnings})
