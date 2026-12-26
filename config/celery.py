"""The Celery app: `celery -A config worker|beat` starts from here.

Django settings prefixed CELERY_ become Celery settings (CELERY_BROKER_URL ->
broker_url); tasks are discovered in each installed app's tasks.py.
"""

import logging.config
import os
from typing import Any

import django
from celery.signals import import_modules, setup_logging, worker_init
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from tenant_schemas_celery.app import CeleryApp

from core.startup import check_database_at_start, check_settings_at_start

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

logger = logging.getLogger(__name__)

# A statement stuck on a lock never holds a worker's process for minutes. A task that
# needs longer sets its own (docs/adr/0069).
STATEMENT_TIMEOUT_S = 10


class PulseApp(CeleryApp):  # type: ignore[misc]
    def send_task(self, *args: Any, **kwargs: Any) -> Any:
        # The library stamps the message with the connection's schema, which needs
        # Django set up. A worker sets it up when it starts; `celery call` never does.
        if not apps.ready and not apps.loading:
            django.setup()
        return super().send_task(*args, **kwargs)


# Every message carries the schema it was queued from, and the task runs there, or
# fails if no organization has that schema.
app = PulseApp("pulse", task_cls="orgs.worker:OrganizationTask")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


@import_modules.connect(sender=app)
def check_settings(**kwargs: Any) -> None:
    """The worker and beat send this once as they start, after Celery's Django
    fixup ran django.setup() and before either connects to the broker."""
    try:
        check_settings_at_start()
        check_database_at_start()
    except ImproperlyConfigured as error:
        # Logged through settings.LOGGING (django.setup() ran), then a plain exit:
        # an exception would add the signal's traceback and Celery's to the message.
        logger.critical("%s", error)
        raise SystemExit(1) from None


@worker_init.connect
def bound_statements(**kwargs: Any) -> None:
    """Before the worker forks: its processes inherit it."""
    from core.db import bound_statements_of_new_connections

    bound_statements_of_new_connections(STATEMENT_TIMEOUT_S)


@worker_init.connect
def enough_processes(sender: Any, **kwargs: Any) -> None:
    """With fewer processes than the setting, an organization's share could be all of
    them (monitors/shares.py). Said, not refused: unfair checks are better than none. The
    other queues' workers run no checks."""
    from django.conf import settings

    conf, queues = sender.app.conf, sender.app.amqp.queues.consume_from
    if conf.task_default_queue not in queues:
        return
    if sender.concurrency < settings.PULSE_WORKER_CONCURRENCY:
        logger.error(
            "This worker has fewer processes (%s) than PULSE_WORKER_CONCURRENCY=%s: "
            "one organization's checks could take them all. Set it in .env to the "
            "processes one worker runs, and start the worker without --concurrency.",
            sender.concurrency,
            settings.PULSE_WORKER_CONCURRENCY,
        )


@setup_logging.connect
def configure_logging(**kwargs: Any) -> None:
    """Celery normally replaces the root logger's handlers with its own format.
    With a receiver on this signal it leaves logging alone, so the worker and
    beat log through settings.LOGGING like the API does."""
    from django.conf import settings

    logging.config.dictConfig(settings.LOGGING)
