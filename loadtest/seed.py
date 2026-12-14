"""Fills the load-test database. Run once, against pulse_loadtest (see LOADTEST.md):

    docker compose -f compose.yaml -f loadtest/compose.loadtest.yaml \
        exec -T api python manage.py shell < loadtest/seed.py

One organization, loadtest, with 50 members, each the contact of 10 monitors, and an
owner with none, who never logs in. Every monitor has a check every 5 minutes for the
last 30 days; the 20 public ones have 90 days, the window of the status page.
"""

from datetime import timedelta

from django.contrib.auth.hashers import make_password
from django.db import connection, transaction
from django.utils import timezone

from accounts.models import User
from monitors.models import Monitor
from orgs import lookup
from orgs import services as orgs
from orgs.members import add_member
from orgs.models import Membership

SLUG = "loadtest"
ACCOUNTS = 50
MONITORS_EACH = 10
PUBLIC_MONITORS = 20
PASSWORD = "loadtest-only-not-a-secret"

# 4.6 million rows in the development database would take a while to undo.
if connection.settings_dict["NAME"] != "pulse_loadtest":
    raise SystemExit("Not the load-test database: start api with `make loadtest-up`.")

if lookup.slug_is_held(SLUG):
    print("Already seeded.")
    raise SystemExit(0)

# Filled before organizations: its accounts hold the emails the seed would create.
if User.objects.filter(email__startswith="loadtest-").exists():
    raise SystemExit(
        "Seeded before organizations: delete pulse_loadtest (LOADTEST.md, the last"
        " command of The same by hand), then seed again."
    )

# One transaction: a seed that fails halfway leaves no organization to say "Already seeded".
with transaction.atomic():
    # One hash for every account: Argon2 fifty times over would only slow the seed.
    password = make_password(PASSWORD)
    users = User.objects.bulk_create(
        User(email=f"loadtest-{n:02}@example.com", password=password)
        for n in range(ACCOUNTS)
    )
    # All in one organization, so each table is as big as before organizations and a
    # difference in the numbers is the cost of entering the organization's schema.
    org = orgs.create_organization("Load test", SLUG, by="loadtest")
    # One owner per organization; the load test logs in as the members only.
    owner = User.objects.create(email="loadtest-owner@example.com", password=password)
    add_member(org, owner, Membership.Role.OWNER)
    members = [add_member(org, user, Membership.Role.MEMBER) for user in users]
    with org:
        # Named per member: a monitor's name is unique in its organization.
        monitors = Monitor.objects.bulk_create(
            Monitor(
                contact=member,
                name=f"service-{number}-{n}",
                url="http://flaky:8000/health",
                timeout_s=5,
                interval_s=300,
            )
            for number, member in enumerate(members)
            for n in range(MONITORS_EACH)
        )
        # Spread over the members, so no single member has the whole status page.
        public = [
            monitor.pk for monitor in monitors[:: len(monitors) // PUBLIC_MONITORS]
        ]
        # Public since before their incidents, which the status page then lists.
        Monitor.objects.filter(pk__in=public).update(
            is_public=True, public_since=timezone.now() - timedelta(days=91)
        )
        with connection.cursor() as cursor:
            # ORDER BY the time, not the monitor: rows land in the table in the order a
            # running Pulse writes them, one monitor's checks scattered among the others'.
            # Seeded monitor by monitor, each one's rows would sit on neighbouring pages
            # and every query for one monitor would look cheaper than it is.
            cursor.execute(
                """
                INSERT INTO checks (monitor_id, checked_at, outcome, status_code, latency_ms, error_type)
                SELECT id, at, CASE WHEN up THEN 'up' ELSE 'down' END,
                       CASE WHEN up THEN 200 END,
                       CASE WHEN up THEN 20 + (random() * 180)::int ELSE 5000 END,
                       CASE WHEN NOT up THEN 'timeout' END
                FROM (
                    SELECT m.id, at, random() > 0.01 AS up
                    FROM monitors m
                    CROSS JOIN LATERAL generate_series(
                        now() - CASE WHEN m.is_public THEN interval '90 days' ELSE interval '30 days' END,
                        now(),
                        interval '5 minutes'
                    ) AS at
                ) AS history
                ORDER BY at
                """
            )
            checks = cursor.rowcount
            cursor.execute(
                """
                INSERT INTO incidents
                    (monitor_id, kind, opened_at, resolved_at, closed_reason, cause)
                SELECT m.id, 'availability', opened_at, opened_at + interval '20 minutes',
                       'recovered', '3 failed checks in a row'
                FROM monitors m
                CROSS JOIN generate_series(
                    now() - interval '80 days', now() - interval '10 days', interval '14 days'
                ) AS opened_at
                WHERE m.is_public
                """
            )
            incidents = cursor.rowcount

with connection.cursor() as cursor:
    # Fresh planner statistics: autovacuum would get to it, but not before the first run.
    cursor.execute("ANALYZE")

print(
    f"{len(members)} members of {SLUG}, {len(monitors)} monitors ({len(public)} public), "
    f"{checks} checks, {incidents} incidents"
)
