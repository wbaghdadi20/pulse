"""The Celery app: `celery -A config worker|beat` starts from here.

Django settings prefixed CELERY_ become Celery settings (CELERY_BROKER_URL ->
broker_url); tasks are discovered in each installed app's tasks.py.
"""

import logging.config
import os
from typing import Any

import django
from celery.signals import setup_logging
from django.apps import apps
from tenant_schemas_celery.app import CeleryApp

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")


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


@setup_logging.connect
def configure_logging(**kwargs: Any) -> None:
    """Celery normally replaces the root logger's handlers with its own format.
    With a receiver on this signal it leaves logging alone, so the worker and
    beat log through settings.LOGGING like the API does."""
    from django.conf import settings

    logging.config.dictConfig(settings.LOGGING)
