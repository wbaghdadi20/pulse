"""A worker with fewer processes than the settings say logs it: an organization's share
of them is worked out from the setting (docs/adr/0069)."""

import logging
from types import SimpleNamespace

import pytest
from celery.signals import worker_init

from config import celery as celery_app


def starting(processes: int, queue: str) -> SimpleNamespace:
    """What Celery's worker_init sends: the worker, before it opens its queues."""
    queues = SimpleNamespace(consume_from={queue: object()})
    return SimpleNamespace(
        concurrency=processes,
        app=SimpleNamespace(
            conf=celery_app.app.conf, amqp=SimpleNamespace(queues=queues)
        ),
    )


def test_a_worker_follows_the_setting(settings):
    assert (
        celery_app.app.conf.worker_concurrency == settings.PULSE_WORKER_CONCURRENCY == 4
    )


def test_a_worker_with_fewer_processes_than_the_setting_says_so_and_starts(
    settings, caplog
):
    settings.PULSE_WORKER_CONCURRENCY = 10

    celery_app.enough_processes(starting(4, "celery"))

    (line,) = caplog.records
    assert line.levelno == logging.ERROR
    assert "fewer processes (4)" in line.message
    assert "PULSE_WORKER_CONCURRENCY=10" in line.message


@pytest.mark.parametrize(
    ("processes", "queue"),
    [(10, "celery"), (12, "celery"), (4, "deliveries"), (1, "scheduler")],
)
def test_enough_processes_or_another_queue_say_nothing(
    settings, caplog, processes, queue
):
    settings.PULSE_WORKER_CONCURRENCY = 10

    celery_app.enough_processes(starting(processes, queue))

    assert not caplog.records


def test_it_is_asked_as_a_worker_starts():
    receivers = [receiver() for _, receiver in worker_init.receivers]

    assert celery_app.enough_processes in receivers
