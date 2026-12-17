"""The purge (docs/adr/0059): what was deleted and is past its `purge_after` is
removed for good, in each organization, one object per transaction. Each kind's
rules live in its app, as a Step named in TENANT_STEPS; this module runs them."""

import logging
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from django.conf import settings
from django.utils.module_loading import import_string

from .models import Organization
from .services import active_tenants
from .tenancy import identity_of, logged_as

log = logging.getLogger(__name__)

# Resolved when the purge runs, so that this shared app imports no tenant app.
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
    started: float = field(default_factory=time.monotonic)

    def line(self) -> str:
        purged = ", ".join(
            f"{kind} {self.purged[kind]}" for kind in sorted(self.purged)
        )
        took = round((time.monotonic() - self.started) * 1000)
        state = "purge off" if self.off else f"purged {purged or 'nothing'}"
        return (
            f"purge: {state}; waiting {self.waiting}; failed {len(self.failed)}; "
            f"{took} ms"
        )


def steps() -> list[Step]:
    found: list[Step] = [import_string(path) for path in TENANT_STEPS]
    return found


def run() -> Summary:
    """Every step in every active organization, oldest first. A failure is logged
    and named in the summary; the others go on."""
    summary = Summary(off=not settings.PULSE_PURGE_ENABLED)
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


def dry_run() -> list[str]:
    """One line per object a run would act on, in every active organization; no
    lock is taken and nothing is written."""
    lines = []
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
    return lines


def _text(counts: dict[str, int]) -> str:
    return ", ".join(f"{name} {count}" for name, count in counts.items())
