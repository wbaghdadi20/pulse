"""The Celery app: `celery -A config worker|beat` starts from here.

Django settings prefixed CELERY_ become Celery settings (CELERY_BROKER_URL ->
broker_url); tasks are discovered in each installed app's tasks.py.
"""

import logging.config
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import django
from celery.signals import import_modules, setup_logging
from django.apps import apps
from django.core.exceptions import ImproperlyConfigured
from kombu.exceptions import (  # type: ignore[attr-defined]
    BatchPublishError,
    OperationalError,
)
from tenant_schemas_celery.app import CeleryApp

from core import redis_guard
from core.startup import check_database_at_start, check_settings_at_start

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

logger = logging.getLogger(__name__)

# 3,000 messages wait 14 ms for Redis in all, one at a time 619 ms (docs/adr/0067).
BATCH_SIZE = 100


class PulseApp(CeleryApp):  # type: ignore[misc]
    _bounded = False

    def bound_publishing(self) -> None:
        """For the processes that answer requests: a publish Redis does not take
        fails after half a second, and at once while it is known to be down
        (docs/adr/0067). Never in a worker, whose consumer reads the same options."""
        self.conf.broker_transport_options = {
            "socket_connect_timeout": redis_guard.TIMEOUT_S,
            "socket_timeout": redis_guard.TIMEOUT_S,
            # Without it kombu tries to connect again for seconds, retry=False or not.
            "max_retries": 0,
        }
        self._bounded = True

    def connection_for_write(self, *args: Any, **kwargs: Any) -> Any:
        connection = super().connection_for_write(*args, **kwargs)
        if self._bounded:
            # Not as `transport`: kombu then no longer reads rediss:// as TLS.
            connection.transport_cls = redis_guard.BoundedTransport
        return connection

    def send_task(self, *args: Any, **kwargs: Any) -> Any:
        # The library stamps the message with the connection's schema, which needs
        # Django set up. A worker sets it up when it starts; `celery call` never does.
        if not apps.ready and not apps.loading:
            django.setup()
        if not self._bounded:
            return super().send_task(*args, **kwargs)
        kwargs["retry"] = False
        if kwargs.get("producer") is not None:
            # Of `batch`, which guards it.
            return super().send_task(*args, **kwargs)
        with self._guarded():
            return super().send_task(*args, **kwargs)

    @property
    def batch_size(self) -> int:
        """How many messages `batch` takes. One in a worker: kombu tries a single
        publish again when the connection was lost, and a batch never."""
        return BATCH_SIZE if self._bounded else 1

    @contextmanager
    def batch(self) -> Iterator[dict[str, Any]]:
        """Around up to `batch_size` publishes, each given the options it yields: they
        are sent as it ends, for one answer of Redis. OperationalError: some may have
        been taken all the same."""
        if not self._bounded:
            yield {}
            return
        with self._guarded(), self.producer_or_acquire() as producer:
            try:
                with producer.batch(BATCH_SIZE):
                    yield {"producer": producer}
            except BatchPublishError as exc:
                raise OperationalError(str(exc.__cause__ or exc)) from exc

    @contextmanager
    def _guarded(self) -> Iterator[None]:
        server = redis_guard.server_of(self.conf.broker_url)
        try:
            with redis_guard.breaker_of(*server).call():
                yield
        except redis_guard.RedisSkipped as exc:
            raise OperationalError(str(exc)) from exc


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


@setup_logging.connect
def configure_logging(**kwargs: Any) -> None:
    """Celery normally replaces the root logger's handlers with its own format.
    With a receiver on this signal it leaves logging alone, so the worker and
    beat log through settings.LOGGING like the API does."""
    from django.conf import settings

    logging.config.dictConfig(settings.LOGGING)
