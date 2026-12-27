"""Waking those that wait for room in their organization's hour (docs/adr/0054). They
have no queue message: a delivery that is done wakes the next, and this run, once a
minute, sees the room that time makes. It runs beside the tick, so it visits only the
organizations that may have a line, and only for RUN_FOR_S."""

import logging
import time
from collections.abc import Iterator
from datetime import datetime

from django.db import transaction
from django.db.models import DateTimeField, ExpressionWrapper, F, Value
from django.db.models.functions import Least

from core import mail
from core.db import database_clock
from orgs import lookup
from orgs.models import Organization
from orgs.services import active_tenants
from orgs.tenancy import current_schema, in_each_organization

from . import deliveries, marks
from .models import Delivery

log = logging.getLogger(__name__)

RUN_FOR_S = 2.0
TIME_LIMIT_S = 10
# Outlives a killed run, and is gone before the next.
ALONE_FOR_S = TIME_LIMIT_S + 5
# Of an organization's line, moved on in one visit.
BATCH = 1000


def wake_all() -> int:
    """How many were woken, in every organization visited. A run that is killed or
    lost costs its minute: the next one goes on with the others."""
    with marks.one_run(ALONE_FOR_S) as alone:
        return sum(in_each_organization("wake_the_lines", wake, _due())) if alone else 0


def _due() -> Iterator[Organization]:
    """Those a run before this one left come first, then who waits longest for a mail:
    the installation's minute is one for all."""
    started = time.monotonic()
    waiting = mail.longest_unserved_first(marks.may_wait(active_tenants()))
    visits = marks.Visits(waiting)
    for n, org in enumerate(visits.those_left_first()):
        if n and time.monotonic() - started > RUN_FOR_S:
            log.warning("lines_left: %s of %s", len(waiting) - n, len(waiting))
            return
        visits.begin(org)
        yield org


def wake() -> int:
    """In the organization the connection is in. No more are awake than may be sent at
    once, so a backlog of messages is not added to."""
    now = database_clock()
    with marks.looked_at() as empty:
        # One behind an earlier delivery too: it is in line once that one ends.
        if not deliveries.without_room(now).exists():
            empty()
            return 0
    keep_the_line(now)
    org = lookup.serving(current_schema())
    return deliveries.serve_the_line(org, in_turn=True) if org else 0


def keep_the_line(now: datetime) -> None:
    """Its rows stay due in the future, so none is taken for one whose message was
    lost, and at most an hour ahead, so a release without the line finds them. Each has
    half an hour to be moved on, so a row somebody holds is left for the next run:
    this waits for no lock."""
    hour = deliveries.HOUR
    with transaction.atomic():
        soon = list(
            deliveries.in_line(now)
            .filter(next_attempt_at__gt=now, next_attempt_at__lte=now + hour / 2)
            .order_by("next_attempt_at")
            .select_for_update(no_key=True, skip_locked=True)
            .values_list("pk", flat=True)[:BATCH]
        )
        Delivery.objects.filter(pk__in=soon).update(
            next_attempt_at=Least(
                Value(now + hour, DateTimeField()),
                ExpressionWrapper(
                    F("age_from") + deliveries.max_age(), DateTimeField()
                ),
            )
        )
