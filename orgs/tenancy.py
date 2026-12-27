"""Typed access to what django-tenants adds to the database connection: which schema
it is in, and switching it. The library ships no type hints."""

import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from typing import TYPE_CHECKING, Any, cast

from django.db import connection, transaction
from django.http import HttpRequest
from django_tenants.utils import get_public_schema_name, schema_context

from core import logs

if TYPE_CHECKING:
    from .models import Organization

PUBLIC_SCHEMA: str = get_public_schema_name()

log = logging.getLogger(__name__)

AFTER_COMMIT_FAILED = "after_commit_failed"


def current_schema() -> str:
    return str(cast(Any, connection).schema_name)


def in_organization() -> bool:
    return current_schema() != PUBLIC_SCHEMA


@contextmanager
def in_schema(schema: str) -> Iterator[None]:
    """Run the block in this schema, then go back to the one the connection was in.
    Already there: nothing changes, so no SET search_path is sent again."""
    if current_schema() == schema:
        yield
        return
    with schema_context(schema):
        yield


def in_public() -> AbstractContextManager[None]:
    return in_schema(PUBLIC_SCHEMA)


def identity_of(org: Organization) -> logs.ServedOrganization:
    return logs.ServedOrganization(
        public_id=str(org.public_id),
        slug=org.slug or "",
        schema_name=org.schema_name,
    )


@contextmanager
def logged_as(org: logs.ServedOrganization | None) -> Iterator[None]:
    """Lines logged in the block carry this organization, or none; afterwards,
    whatever they carried before."""
    token = logs.organization.set(org)
    try:
        yield
    finally:
        logs.organization.reset(token)


def current_organization() -> logs.ServedOrganization:
    """The organization being served or worked for, in whose schema the connection
    is: the request's or the task's."""
    org = logs.organization.get()
    if org is None or org.schema_name != current_schema():
        raise RuntimeError(f"not working for the organization of {current_schema()}")
    return org


def on_commit(work: Callable[[], object], *, name: str | None = None) -> None:
    """Run `work` once the current transaction commits, in the schema the connection
    is in now (by the commit it may be in another), with the organization its lines
    carry now. The only caller of Django's. What was committed stays committed: a
    failure is logged under `name` (else the callable's), never raised, and the work
    registered after it still runs."""
    schema = current_schema()
    org = logs.organization.get()
    named = name or _name_of(work)

    def run() -> None:
        with logged_as(org):
            try:
                with in_schema(schema):
                    work()
            except Exception as exc:
                log.error(
                    "%s: %s %s",
                    AFTER_COMMIT_FAILED,
                    named,
                    type(exc).__name__,
                    exc_info=True,
                )

    transaction.on_commit(run, robust=True)


def _name_of(work: Callable[[], object]) -> str:
    """Its module and qualified name; a callable without them (a partial, an instance)
    by its type's, never its repr, which can show its arguments."""
    if not hasattr(work, "__qualname__"):
        work = type(work)
    return f"{work.__module__}.{work.__qualname__}"


def request_schema(request: HttpRequest) -> str | None:
    """The organization's schema the middleware entered for this request; None
    outside /t/<slug>/."""
    schema: str | None = getattr(request, "tenant_schema", None)
    return schema


def in_each_organization[T](task: str, work: Callable[[], T]) -> list[T]:
    """Run `work` in every organization's schema. One failing does not stop the others:
    it is logged, and the task fails at the end, naming them all."""
    results, failed = tried_in_each_organization(task, work)
    if failed:
        raise RuntimeError(f"{task} failed in {', '.join(map(str, failed))}")
    return results


def tried_in_each_organization[T](
    task: str, work: Callable[[], T]
) -> tuple[list[T], list[Organization]]:
    """in_each_organization for a caller that uses what worked: the results, and the
    organizations where it failed, each logged. It must say that they are missing."""
    from .services import active_tenants  # services imports this module

    results: list[T] = []
    failed: list[Organization] = []
    for org in active_tenants():
        with logged_as(identity_of(org)):
            try:
                with org:
                    results.append(work())
            except Exception:
                log.exception("%s failed in %s", task, org)
                failed.append(org)
    return results, failed
