"""GET /metrics while another session holds the tables (docs/adr/0066-metrics.md, "How
long a page may take"). Apart from test_metrics.py: its tests run in a transaction, which
would hold the tables itself."""

import logging
import time
from collections.abc import Iterator

import psycopg
import pytest
from django.db import connection
from psycopg import sql

from core import metrics, pipeline


@pytest.fixture(autouse=True)
def forgotten(monkeypatch, tmp_path) -> Iterator[None]:
    monkeypatch.setattr(metrics, "LOCKED", tmp_path / "lock")
    metrics.LOCKED.touch()
    monkeypatch.setattr(pipeline, "ping", lambda url: None)
    monkeypatch.setattr(metrics, "_queues", dict)
    pipeline.forget()
    metrics.forget()
    yield
    pipeline.forget()
    metrics.forget()


@pytest.fixture
def locked_tables(committed) -> Iterator[None]:
    """Another session holds acme's monitors, as a migration or a restore may."""
    with psycopg.connect(
        **{
            name: value
            for name, value in connection.get_connection_params().items()
            if name in ("dbname", "user", "password", "host", "port")
        }
    ) as other:
        other.execute(
            sql.SQL("LOCK TABLE {}.monitors, {}.deliveries").format(
                *[sql.Identifier(committed.schema_name)] * 2
            )
        )
        yield


@pytest.mark.usefixtures("locked_tables")
def test_the_whole_page_has_one_time_limit_whatever_each_read_may_take(
    monkeypatch, settings, caplog
):
    settings.PULSE_DEPENDENCY_TIMEOUT_S = 10  # the longest allowed
    monkeypatch.setattr(metrics, "PAGE_LIMIT_S", 1.0)
    started = time.monotonic()

    with caplog.at_level(logging.WARNING, logger="core.metrics"):
        page = metrics.exposition()

    assert time.monotonic() - started < 5
    assert "pulse_redis_up 1" in page
    assert 'pulse_backup_state{copies="dumps",state="ok"} 1' in page
    assert "pulse_check_lag_seconds" not in page
    assert "metrics: Postgres was not read" in caplog.text


@pytest.mark.usefixtures("locked_tables")
def test_a_signal_the_page_had_no_time_for_is_absent_and_not_failed(
    monkeypatch, settings
):
    """Not kept either: /ready/pipeline gives it its own time."""
    settings.PULSE_DEPENDENCY_TIMEOUT_S = 10
    monkeypatch.setattr(metrics, "PAGE_LIMIT_S", 1.0)

    page = metrics.exposition()

    assert 'pulse_ready{signal="redis"} 1' in page
    assert 'signal="scheduler"' not in page
    assert 'signal="delivering"' not in page
    monkeypatch.setitem(pipeline.SIGNALS, "scheduler", lambda: pipeline.OK)
    monkeypatch.setitem(pipeline.SIGNALS, "delivering", lambda: pipeline.OK)
    assert pipeline.verdicts() == dict.fromkeys(pipeline.SIGNALS, True)
