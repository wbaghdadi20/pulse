"""Logging: one JSON object per line on stdout, the same in every process.

Why JSON on stdout, and what each process needed: docs/adr/0017-json-logs-and-request-ids.md
"""

import json
import logging
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from celery import Task, current_task
from celery.app.trace import LOG_RECEIVED, LOG_SUCCESS
from celery.signals import before_task_publish, task_postrun, task_prerun
from pythonjsonlogger.core import RESERVED_ATTRS

LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

# The id of the request being served. Set and cleared by core.middleware; None
# anywhere else. A ContextVar is per thread and per asyncio task, so two requests
# served at the same time each see their own.
request_id: ContextVar[str | None] = ContextVar("request_id", default=None)


def request_or_task_id() -> str:
    """What a record of a change keeps as its request id: the request's (in a task,
    the one it was queued from), else the running task's own, else none."""
    current = request_id.get()
    if current is not None:
        return current
    if current_task and current_task.request.id:
        return str(current_task.request.id)
    return ""


@dataclass(frozen=True)
class ServedOrganization:
    public_id: str
    slug: str
    # Not logged: lines name an organization by its public id and slug only.
    schema_name: str


# The organization being served or worked for, set by orgs: its middleware, every
# task, each pass of a loop over organizations. None in public. Cleared with the
# request id.
organization: ContextVar[ServedOrganization | None] = ContextVar(
    "organization", default=None
)


@dataclass(frozen=True)
class LoggedKey:
    id: int
    # The 8 characters shown in lists: not a secret (docs/adr/0039).
    prefix: str


api_key: ContextVar[LoggedKey | None] = ContextVar("api_key", default=None)


class ContextFilter(logging.Filter):
    """Adds the current request's id, its organization and API key, and the running
    Celery task's id and name to every record, whichever logger made it.

    The request needs a variable of ours because Django keeps no "current request".
    Celery does keep a current task, so that one is read from Celery.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        current = request_id.get()
        if current is not None:
            record.request_id = current
        served = organization.get()
        if served is not None:
            record.organization_id = served.public_id
            record.organization = served.slug
        key = api_key.get()
        if key is not None:
            record.api_key_id = key.id
            record.api_key_prefix = key.prefix
        # A task called as a plain function is "current" too, but has no id.
        if current_task and current_task.request.id:
            record.task_id = current_task.request.id
            record.task = current_task.name
        return True


SPEAK_FOR_THEMSELVES = frozenset({"monitors.tasks.run_check"})


class RoutineTaskFilter(logging.Filter):
    """Drops Celery's "received" and "succeeded" lines of those tasks, which would be
    most of the log (docs/adr/0017, amended 2026-12-27). Celery's lines about a
    failure, a kill or a discarded message stay."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.msg not in (LOG_RECEIVED, LOG_SUCCESS):
            return True
        return getattr(record, "data", {}).get("name") not in SPEAK_FOR_THEMSELVES


# A task queued while a request is being served takes the request's id with it, in
# the message headers, so the worker's lines can be found by the same id. A task
# that beat queued has none.


@before_task_publish.connect
def send_request_id(headers: dict[str, Any], **kwargs: Any) -> None:
    current = request_id.get()
    if current is not None:
        headers["request_id"] = current


@task_prerun.connect
def take_request_id(task: Task[Any, Any], **kwargs: Any) -> None:
    # A task run in place (apply) is still inside its caller's request.
    if not task.request.is_eager:
        request_id.set(getattr(task.request, "request_id", None))


@task_postrun.connect
def clear_request_id(task: Task[Any, Any], **kwargs: Any) -> None:
    """After Celery's own line about the task, which carries both too."""
    if not task.request.is_eager:
        request_id.set(None)
        organization.set(None)


# What a line keeps of a text its caller chose, counted as the line writes it: JSON
# spells one control character in six. Enough for the longest route
# (tests/core/test_anonymous_lines.py).
CALLER_TEXT_LIMIT = 128


def shortened(text: str) -> str:
    """The text, or its start and its length when it takes over CALLER_TEXT_LIMIT."""
    if len(text) <= CALLER_TEXT_LIMIT and _written(text) <= CALLER_TEXT_LIMIT:
        return text
    end = f"... ({len(text)} characters)"
    room = CALLER_TEXT_LIMIT - len(end)
    start = text[:room]
    while _written(start) > room:
        start = start[: len(start) * room // _written(start)]
    return start + end


def _written(text: str) -> int:
    return len(json.dumps(text)) - 2


class CallerTextFilter(logging.Filter):
    """Shortens what a caller chose in the lines Django and gunicorn write about a
    request they refuse, so that nobody fills the api's log faster by sending more
    (docs/adr/0017, amended 2026-12-27). core.middleware shortens its own path."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.name == "django.request" or record.name.startswith(
            "django.security."
        ):
            self._shorten(record)
            # A refusal's traceback is Django's own code, and repeats the text.
            if getattr(record, "status_code", 500) < 500:
                record.exc_info = None
                record.exc_text = None
        elif record.name == "gunicorn.error" and str(record.msg).startswith(
            "Invalid request from "
        ):
            self._shorten(record)
        return True

    def _shorten(self, record: logging.LogRecord) -> None:
        record.msg, record.args = shortened(record.getMessage()), ()


def logging_config(level: str) -> dict[str, Any]:
    """The dictConfig shared by Django (settings.LOGGING), the Celery worker and
    beat (config/celery.py) and gunicorn (gunicorn.conf.py)."""
    if level not in LEVELS:
        raise ValueError(f"PULSE_LOG_LEVEL={level!r} is not one of {', '.join(LEVELS)}")
    return {
        "version": 1,
        "disable_existing_loggers": False,
        "filters": {
            "context": {"()": "core.logs.ContextFilter"},
            "routine_tasks": {"()": "core.logs.RoutineTaskFilter"},
            "caller_text": {"()": "core.logs.CallerTextFilter"},
        },
        "formatters": {
            "json": {
                "()": "pythonjsonlogger.json.JsonFormatter",
                "fmt": ["levelname", "name", "message"],
                "rename_fields": {"levelname": "level", "name": "logger"},
                "timestamp": "time",
                # Django attaches the request object to its records. Its text form
                # includes the query string, which the logs otherwise never show.
                "reserved_attrs": [*RESERVED_ATTRS, "request"],
            }
        },
        "handlers": {
            "stdout": {
                "class": "logging.StreamHandler",
                "stream": "ext://sys.stdout",
                "formatter": "json",
                # On the handler, not on a logger: a logger's filters are skipped
                # for records that reach it from a child logger.
                "filters": (
                    ["caller_text", "context"]
                    if level == "DEBUG"
                    else ["routine_tasks", "caller_text", "context"]
                ),
            },
            "null": {"class": "logging.NullHandler"},
        },
        "root": {"handlers": ["stdout"], "level": level},
        "loggers": {
            # Each of these arrives with a plain-text handler of its own. Naming
            # them here removes it; "django" then reaches the root handler, and
            # gunicorn's, which does not propagate, is given the handler directly.
            "django": {"handlers": [], "propagate": True},
            "gunicorn.error": {"handlers": ["stdout"], "propagate": False},
            # runserver's line per request. The middleware writes one with the id.
            "django.server": {"handlers": ["null"], "propagate": False},
            # At INFO httpx logs every request with its full URL. A monitor's URL
            # is its owner's, and may carry a key in the query string.
            "httpx": {"level": "WARNING"},
            # Under httpx, at DEBUG: the host called and the answer's headers, cookies
            # and a redirect's URL included.
            "httpcore": {"level": "WARNING"},
        },
    }
