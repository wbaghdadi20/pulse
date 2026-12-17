"""The purge (docs/adr/0059): what was deleted and is past its `purge_after` is
removed for good, one object per transaction. Deleted organizations first, with
their schema (Part 4), then the release of the slugs whose hold is over, then, in
each active organization, each kind of object: those rules live in its app, as a
Step named in TENANT_STEPS."""

import logging
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from django.conf import settings
from django.db import ProgrammingError, connection, transaction
from django.db.models import DateTimeField, ExpressionWrapper, Value
from django.db.models.functions import Greatest
from django.utils.module_loading import import_string
from psycopg import sql

from core.db import ClockTimestamp, delete_at_once
from monitors import status_page

from . import checks, operator_log, schemas
from .models import Invite, Membership, Organization
from .operator_log import OperatorAction
from .services import active_tenants
from .tenancy import identity_of, in_public, in_schema, logged_as

log = logging.getLogger(__name__)

# pg_advisory_lock's two-key form, with the organization's id: held by migrate_all
# while it migrates that schema, tried by drop_schema.
ORGANIZATION_LOCK = 7_011_989

TENANT_STEPS = ("monitors.purge.STEP", "notifications.purge.STEP")


@dataclass(frozen=True)
class Purged:
    """Removed, or emptied (`what`), with the rows removed along."""

    counts: dict[str, int]
    what: str = "purged"


DELIVERIES_IN_FLIGHT = "deliveries in flight"

# A purged organization's row keeps its ids, schema name, dates and its slug until
# the release; these columns are cleared (ck_organization_purged holds them to it).
ORGANIZATION_CLEARED: dict[str, Any] = {
    "name": "",
    "created_at": None,
    "deleted_by_id": None,
    "delete_reason": None,
}


@dataclass(frozen=True)
class Waiting:
    """Left for a later run, nothing changed."""

    reason: str


@dataclass(frozen=True)
class Gone:
    """Nothing to do: restored, purged already, or locked by someone else now."""


type Outcome = Purged | Waiting | Gone


@dataclass(frozen=True)
class Preview:
    """What a run would do to one object, read without a lock."""

    purge_after: datetime
    action: str  # "purge", "delete", "empty", or "wait: <reason>"
    counts: dict[str, int]


@dataclass(frozen=True)
class Step:
    """One kind of object. `due` lists the ids past their purge_after, in the order
    they are purged; `purge` does one in its own transaction; `preview` says what
    it would do, without a lock or a write."""

    kind: str
    due: Callable[[], list[int]]
    purge: Callable[[int], Outcome]
    preview: Callable[[int], Preview | None]


@dataclass
class Summary:
    off: bool
    purged: Counter[str] = field(default_factory=Counter)
    waiting: int = 0
    failed: list[str] = field(default_factory=list)
    released: int = 0
    started: float = field(default_factory=time.monotonic)

    def line(self) -> str:
        purged = ", ".join(
            f"{kind} {self.purged[kind]}" for kind in sorted(self.purged)
        )
        took = round((time.monotonic() - self.started) * 1000)
        state = "purge off" if self.off else f"purged {purged or 'nothing'}"
        return (
            f"purge: {state}; waiting {self.waiting}; failed {len(self.failed)}; "
            f"slugs released {self.released}; {took} ms"
        )


def steps() -> list[Step]:
    found: list[Step] = [import_string(path) for path in TENANT_STEPS]
    return found


def run() -> Summary:
    """The deleted organizations, the slugs due for release, then every step in
    every active organization, oldest first. A failure is logged and named in the
    summary; the others go on."""
    summary = Summary(off=not settings.PULSE_PURGE_ENABLED)
    _purge_organizations(summary)
    _release(summary)
    for org in active_tenants():
        with logged_as(identity_of(org)):
            try:
                with org:
                    for step in steps():
                        _purge_each(step, org, summary)
            except Exception:
                log.exception("purge failed in %s", org)
                summary.failed.append(str(org))
    log.info(summary.line())
    return summary


def _purge_each(step: Step, org: Organization, summary: Summary) -> None:
    for pk in step.due():
        if summary.off:
            log.info("purge off: %s %d in %s left as it is", step.kind, pk, org)
            continue
        try:
            outcome = step.purge(pk)
        except Exception:
            log.exception("purge of %s %d failed in %s", step.kind, pk, org)
            summary.failed.append(f"{step.kind} {pk} in {org}")
            continue
        match outcome:
            case Purged(counts=counts, what=what):
                summary.purged[step.kind] += 1
                log.info("%s %s %d in %s: %s", what, step.kind, pk, org, _text(counts))
            case Waiting(reason=reason):
                summary.waiting += 1
                log.info("purge of %s %d in %s waits: %s", step.kind, pk, org, reason)
            case Gone():
                log.debug("purge of %s %d in %s: nothing to do", step.kind, pk, org)


@dataclass(frozen=True)
class DryRun:
    lines: list[str]
    slugs: int

    def total(self) -> str:
        objects = len(self.lines) - self.slugs
        return (
            f"{_counted(objects, 'object', 'past its purge_after')}, "
            f"{_counted(self.slugs, 'slug', 'past its hold')}"
        )


def _counted(count: int, noun: str, what: str) -> str:
    if count == 1:
        return f"1 {noun} {what}"
    return f"{count} {noun}s {what.replace(' its ', ' their ')}"


def dry_run() -> DryRun:
    """One line per object a run would act on: each deleted organization, each slug
    due for release, then what is due in every active organization. No lock is
    taken and nothing is written."""
    lines = [*map(_organization_preview, organizations_due())]
    slugs = [
        f"slug {org.slug} of organization {org.public_id}: slug_held_until "
        f"{_iso(org.slug_held_until)}, release"
        for org in slugs_due()
    ]
    lines += slugs
    for org in active_tenants():
        with logged_as(identity_of(org)), org:
            for step in steps():
                for pk in step.due():
                    preview = step.preview(pk)
                    if preview is not None:
                        lines.append(
                            f"{step.kind} {pk} in {org}: purge_after "
                            f"{preview.purge_after.isoformat()}, {preview.action}; "
                            f"{_text(preview.counts)}"
                        )
    return DryRun(lines, len(slugs))


def _text(counts: dict[str, int]) -> str:
    return ", ".join(f"{name} {count}" for name, count in counts.items())


# --- organizations (docs/adr/0059, Part 4) ------------------------------------------


class UnsafeSchema(RuntimeError):
    """The schema of the row is not one the purge may drop."""


def _due() -> Any:
    return Organization.objects.any_state().filter(
        deleted_at__isnull=False,
        purge_after__lte=ClockTimestamp(),
        purged_at__isnull=True,
    )


def organizations_due() -> list[Organization]:
    """Deleted organizations past their purge_after, oldest purge_after first."""
    with in_public():
        return list(
            _due()
            .order_by("purge_after", "id")
            .only("public_id", "slug", "schema_name", "purge_after")
        )


def _named(org: Organization) -> str:
    return f"organization {org.public_id} ({org.slug or ''})"


def _purge_organizations(summary: Summary) -> None:
    for org in organizations_due():
        with logged_as(identity_of(org)):
            if summary.off:
                log.info("purge off: %s left as it is", _named(org))
                continue
            try:
                outcome = purge_organization(org.pk)
            except Exception:
                log.exception("purge of %s failed", _named(org))
                summary.failed.append(_named(org))
                continue
            match outcome:
                case Purged(counts=counts):
                    summary.purged["organization"] += 1
                    log.info("purged %s: %s", _named(org), _text(counts))
                case Waiting(reason=reason):
                    summary.waiting += 1
                    log.info("purge of %s waits: %s", _named(org), reason)
                case Gone():
                    log.debug("purge of %s: nothing to do", _named(org))


def purge_organization(pk: int) -> Outcome:
    """Its schema dropped, its invites and memberships deleted, its row kept with
    its ids, dates and slug, held PULSE_SLUG_REUSE_DAYS from now unless held
    longer already: all of it in one transaction, or none of it."""
    with in_public(), transaction.atomic():
        org: Organization | None = (
            _due().select_for_update(skip_locked=True).filter(pk=pk).first()
        )
        if org is None:
            if _due().filter(pk=pk).exists():
                return Waiting("its row is locked by another transaction")
            return Gone()
        if not drop_schema(org):
            return Waiting("being migrated")
        invites = delete_at_once(Invite.objects.filter(organization=org))
        memberships = delete_at_once(Membership.objects.filter(organization=org))
        counts = {"memberships": memberships, "invites": invites}
        held = ExpressionWrapper(
            ClockTimestamp() + Value(timedelta(days=settings.PULSE_SLUG_REUSE_DAYS)),
            output_field=DateTimeField(),
        )
        Organization.objects.filter(pk=org.pk).update(
            **ORGANIZATION_CLEARED,
            purged_at=ClockTimestamp(),
            # Greatest skips a null on Postgres: an earlier, longer hold stays.
            slug_held_until=Greatest("slug_held_until", held),
        )
        kept = Organization.objects.values("purged_at", "slug_held_until").get(
            pk=org.pk
        )
        operator_log.record(
            "purge",
            OperatorAction.ORGANIZATION_PURGED,
            organization=org,
            changes={
                "deleted_at": _iso(org.deleted_at),
                "purge_after": _iso(org.purge_after),
                "purged_at": _iso(kept["purged_at"]),
                "slug_held_until": _iso(kept["slug_held_until"]),
                **counts,
            },
        )
        with in_schema(org.schema_name):
            status_page.invalidate()
    return Purged(counts)


def drop_schema(org: Organization) -> bool:
    """In the caller's transaction, which holds the organization's row: False, with
    nothing dropped, while migrate_all migrates it. Never while public holds a tenant
    app's table: a statement still running in the dropped schema would use it."""
    assert connection.in_atomic_block, "the advisory lock lasts one transaction"
    if org.schema_name != schemas.schema_name(org.pk):
        raise UnsafeSchema("its schema is not org_<id>")
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_try_advisory_xact_lock(%s, %s)", [ORGANIZATION_LOCK, org.pk]
        )
        (granted,) = cursor.fetchone()
    if not granted:
        return False
    if found := checks.tenant_tables_in_public():
        raise RuntimeError(
            f"public holds {', '.join(found)}: no schema is dropped while it does"
        )
    with connection.cursor() as cursor:
        cursor.execute(
            sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE")
            .format(sql.Identifier(org.schema_name))
            .as_string()
        )
        cursor.execute(
            "DELETE FROM public.schema_releases WHERE schema_name = %s",
            [org.schema_name],
        )
    return True


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat()


def _organization_preview(org: Organization) -> str:
    monitors, checks_kept = _rows_in(org.schema_name)
    return (
        f"{_named(org)}: purge_after {_iso(org.purge_after)}, purge; "
        f"monitors {monitors}, checks {checks_kept}"
    )


def _rows_in(schema: str) -> tuple[int, int]:
    """Its monitors (deleted ones too) and checks; none once its schema is gone,
    also when a purge drops it while this reads."""
    with in_public(), connection.cursor() as cursor:
        try:
            with transaction.atomic():
                cursor.execute(
                    sql.SQL(
                        "SELECT (SELECT count(*) FROM {schema}.monitors),"
                        " (SELECT count(*) FROM {schema}.checks)"
                    )
                    .format(schema=sql.Identifier(schema))
                    .as_string()
                )
                monitors, checks_kept = cursor.fetchone()
        except ProgrammingError:
            cursor.execute("SELECT to_regnamespace(%s) IS NULL", [schema])
            if cursor.fetchone()[0]:
                return 0, 0
            raise
    return monitors, checks_kept


# --- the slug's release ---------------------------------------------------------------


def slugs_due() -> list[Organization]:
    with in_public():
        return list(
            Organization.objects.any_state()
            .filter(
                purged_at__isnull=False,
                slug_held_until__lte=ClockTimestamp(),
                slug_released_at__isnull=True,
            )
            .order_by("slug_held_until", "id")
            .only("public_id", "slug", "slug_held_until")
        )


def _release(summary: Summary) -> None:
    if summary.off:
        for org in slugs_due():
            log.info("purge off: slug of organization %s not released", org.public_id)
        return
    try:
        released = release_slugs()
    except Exception:
        log.exception("release of slugs failed")
        summary.failed.append("slug release")
        return
    for public_id in released:
        log.info("slug of organization %s released", public_id)
    summary.released = len(released)


def release_slugs() -> list[uuid.UUID]:
    """One statement: run again, it changes nothing more. Logs and returns public
    ids only: a released slug is kept nowhere."""
    with in_public(), connection.cursor() as cursor:
        cursor.execute(
            "UPDATE public.organizations"
            " SET slug = NULL, slug_released_at = clock_timestamp()"
            " WHERE purged_at IS NOT NULL AND slug_held_until <= clock_timestamp()"
            " AND slug_released_at IS NULL RETURNING public_id"
        )
        return sorted(public_id for (public_id,) in cursor.fetchall())
