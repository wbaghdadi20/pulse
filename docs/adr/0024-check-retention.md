# 24. Raw checks are kept a week; older ones survive as hourly sums with latency buckets

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas"); the thresholds line
  edited 2026-11-25 (ADR 0004's amendment of that day); amended 2026-12-02 (an hour counts outcomes and checks run during maintenance, ADR 0037); a change accepted 2026-12-02 (an hour keeps status codes and causes, ADR 0038), built 2026-12-03; amended 2026-12-03 (each deletion is one statement); amended 2026-12-25 (a percentile is the nearest rank everywhere); amended 2026-12-25 (an open incident keeps the checks that can end it); amended 2026-12-26 (an hour keeps the time its checks stand for, ADR 0065)
- Date: 2026-11-15 (D10 Extra)

## Context

Every check is a row in `checks`, and nothing ever deleted one. 500 monitors
checked every 5 minutes write 52 million rows a year, and ten times that at one
check every 30 seconds. The uptime endpoint and the status page read up to 90
days of them.

What is asked of old checks is narrow: how many there were, how many failed, and
the p95 of their latency, over 7, 30 or 90 days. A single old check is never
shown.

## Options

1. **Keep everything.** Exact answers. The table, its index and every backup
   grow for as long as Pulse runs.
2. **Delete rows older than 90 days and nothing else.** Bounded and still exact.
   The table stays thirteen times larger than a week of checks, and every 90-day
   read still walks every row.
3. **Hourly sums: count, failures and the hour's p95**, as the ticket describes.
   Counts add up exactly. A p95 does not: there is no way to get the p95 of a
   month from the p95 of each hour. Tried on the load-test data with the obvious
   stand-in, the average of the hourly p95 weighted by checks, it reported
   460 ms for a monitor whose p95 over the same 30 days of rows was 193 ms. An
   hour holds 12 checks there, so one timeout among them is that hour's "p95",
   and one hour in ten has one.
4. **Hourly sums with latencies counted in buckets** (chosen). Bucket counts of
   two hours add up to the bucket counts of both, and a percentile can be read
   from counts. Prometheus histograms and HDR histograms are this idea.
5. **Partition `checks` by day and drop old partitions.** Deleting becomes
   instant and leaves no dead rows behind. It composes with option 4 and is the
   next step at a larger size. Partitions have to be created ahead of time, and
   Django has no support for them.
6. **A time-series database or extension** (TimescaleDB's continuous
   aggregates). Built for exactly this. A different database image and a
   dependency on an extension, for one table.

For where the buckets live: a row per hour and bucket would be ten rows where
there is now one and would give most of the saving back. They are a JSON object
in the hour's row.

## Decision

**Buckets** (`monitors/latency.py`). Bucket `b` holds latencies from `1.1^b` to
`1.1^(b+1)` ms. Each bucket is 10% wider than the last, so the middle of a
bucket is within 5% of any latency in it, at 20 ms and at 20 s alike, in at most
109 buckets up to a 30 s timeout. The percentile is the middle of the bucket
that holds the latency of that rank.

**Rolling up** (`monitors/retention.py`). `check_hours` has one row per monitor
and clock hour (UTC): `checks`, `failures`, `latency_buckets`. Beat queues
`roll_up_checks` at ten past every hour. It sums up every hour that ended at
least five minutes ago and is not summed up yet, in one
`INSERT ... SELECT ... ON CONFLICT DO UPDATE`, so the rows never pass through
Python and running it twice, or twice at once, leaves the same rows. How far it
has got is not stored anywhere: it is the newest hour in `check_hours`.

**Deleting.** The same task then deletes raw checks older than
`PULSE_RAW_CHECK_DAYS` (default 7, cut at the top of an hour), but never one
whose hour is not summed up yet, and hourly rows older than 91 days, one day
more than the longest window anything reads.

**Reading** (`monitors/uptime.py`). A window of at most `PULSE_RAW_CHECK_DAYS`
is computed from raw checks as before and is exact. A longer one is the hourly
rows from the top of its first hour, plus the raw checks newer than the last
hour summed up. A check is in exactly one of the two.

## Consequences

Measured on a copy of the load-test database: 4,666,100 checks of 500 monitors.

- The first run summed them up into 388,800 hourly rows in 7.3 s and deleted
  3,657,100 raw checks in 1.5 s. Every later run handles one hour.
- Storage now depends on the number of monitors and how often they are checked,
  not on how long Pulse has run: a week of raw checks and 91 days of hours.
- Counts and uptime stay exact. p95 over 30 and 90 days is within 5% of the
  nearest rank of the checks themselves: 198 ms where the rows gave 193 ms. Over 7
  days it is still exact. (The 193 ms was interpolated, as every p95 over raw checks
  was until the amendment of 2026-12-25; against such a figure the 5% did not hold.)
- A 30- or 90-day window starts at the top of an hour, so it can include up to
  59 minutes more than asked for: 8,641 checks instead of 8,632 in the test.
- Reads did not get faster at this check interval. Uptime over 30 days went
  from one index-only query (2.2 ms) to three queries (4.4 ms), and the status
  page's 90 days from 62 ms to 83 ms, most of it Postgres unpacking the JSON
  buckets. What changed is that the cost no longer grows with the check
  interval or with time: a monitor checked every 30 s has the same 720 hourly
  rows a month as one checked every 5 minutes.
- An hourly row with its indexes is about 300 bytes, the size of two or three
  raw checks. The saving is 12 checks to one row at a 5-minute interval and 120
  to one at 30 seconds. At one check an hour there is none.
- Deleting does not shrink the `checks` file. Postgres reuses the space for new
  rows; giving it back to the system takes `VACUUM FULL` or option 5.
- There is no index on `checked_at` alone, so the hourly roll-up and delete
  each scan the raw table. That is a week of rows once an hour. (No longer: the
  amendment of 2026-12-26.)
- A single check older than a week cannot be looked at any more, only its
  hour's sums. A monitor not checked for a week shows no `latest_check`.
- Incident detection reads the last N raw checks of a monitor, and resolving the
  last M. At the longest `interval_s`, a day, a week of raw checks holds seven
  or eight of them, so Pulse refuses to start when N or M is more than
  `PULSE_RAW_CHECK_DAYS` (`pulse.E014`, [ADR 0004](0004-incident-detection.md),
  amendment of 2026-11-25).
- A check saved more than five minutes after its hour ended is never summed
  up: it is counted for a week and then lost. A check's row is written when its
  probe finishes, and a probe is killed at 75 s.
- If the roll-up stops for more than a week nothing is lost: checks whose hour
  is not summed up are not deleted, and the next run catches up.
- The roll-up and the bucket sum are raw SQL, the only two statements in the
  app that are. Both are fixed text with parameters; the ORM cannot express
  `INSERT ... SELECT` or `jsonb_each_text`.

## Amended 2026-11-20 (Tenancy, "Organizations and their schemas")

Checks and hours live in each organization's schema ([ADR 0026](0026-schema-per-tenant.md)).
`roll_up_checks` runs the roll-up, prune and forget in each organization in turn;
the raw SQL is unchanged and names no schema, so it acts on the one it runs in.
They are no longer the only raw SQL in the app: `orgs/services.py` and
`orgs/template.py` add the template's and the advisory locks' statements,
`CREATE SCHEMA` and the constraint renames after a clone, and
`monitors/management/commands/seed_checks.py` its insert. Values travel as
parameters and identifiers through `psycopg.sql.Identifier`.

When to revisit: only if [ADR 0026](0026-schema-per-tenant.md) is reopened; this amendment makes no choice of its own.

## Amended 2026-12-02: an hour counts outcomes and checks run during maintenance ([ADR 0037](0037-check-outcomes-and-expected-status.md))

Built by "A check's outcome". `failures` counts `down` checks, which is what "not
ok" meant, and each hourly row also keeps `degraded` and, for the checks run
during maintenance, `maintenance_checks`, `maintenance_failures` (`down`) and
`maintenance_degraded`: four integers, 0 for every hour rolled up before (no
check was `degraded` or marked then), in the same single, repeatable statement.
Uptime over hourly rows leaves the checks run during maintenance out, as over raw
checks. `maintenance_degraded` is read by nothing yet; it cannot be rebuilt once
the raw checks are gone, and a later target on the slow share needs it.

Measured on one organization's week of 1,008,000 raw checks of 500 monitors: the
first run summed 1,002,000 of them into 83,500 hourly rows in 1.8 s; a row is 255
bytes (`pg_column_size`, without its indexes), the four integers 16 of them.
Adding the columns to 1,008,500 existing hourly rows is part of migration `0018`
(ADR 0037's amendment). Options and why: ADR 0037.

When to revisit: this note makes no choice of its own; the signals are ADR 0037's
and this ADR's.

## Accepted 2026-12-02, planned: an hour keeps status codes and causes ([ADR 0038](0038-slow-responses-and-status-codes.md))

Not built yet. When ADR 0038 is built, each hourly row also keeps
`status_counts` per code received, `error_counts` per cause and
`passing_latency_buckets` (correct answers only), next to the counts above, in the
same single, repeatable statement. A code from 600 to 999 is counted like any other; the breakdown sums
those under `other` when it reads them. Hours rolled up before have `{}`. The estimate, to be measured on the
load-test copy as this ADR's numbers were, the measurement deciding: 150 to 250
bytes more per row (`passing_latency_buckets` is about as large as
`latency_buckets`), 165 to 275 MB more at 500 monitors. Retention does not
change.

When to revisit: when ADRs 0037 and 0038 are built (their pull requests amend this note with what was built and measured) or reopened; this note makes no choice of its own.

Built: the amendment of 2026-12-03, "an hour keeps status codes and causes", below.

## Amended 2026-12-03: each deletion is one statement

Since the tenancy amendment, django-tenants connects receivers to every model's
`pre_delete` and `post_delete`, so `QuerySet.delete()` no longer takes Django's
fast path. Deleting a week of old checks read every one of them into the worker,
sent two signals for each, then deleted them by id, 100 at a time. The 1.5 s
under Consequences was measured before django-tenants. `prune()` and `forget()`
now go through `core.db.delete_at_once`, as the daily deletions of sessions and
account events do ([ADR 0030](0030-sessions.md)), and their tests count every
statement: the read of how far the roll-up has got and one `DELETE` for the
checks, one `DELETE` for the hours.

Measured in one organization holding two weeks of raw checks of 500 monitors at
one every 5 minutes, 2,016,500 checks, the week to delete being 1,008,000 of
them, each way inside a transaction then rolled back:

| Way | Time | The worker's memory at its peak |
| --- | --- | --- |
| `QuerySet.delete()` | 15.4 s | from 69 MB to 891 MB |
| `delete_at_once` | 0.3 s | 69 MB, unchanged |

| Deleting old checks and hours | Gives | Costs |
| --- | --- | --- |
| **`core.db.delete_at_once`** (chosen) | one statement, the filter still written with the ORM; the same memory however many rows go | a private Django method (`_raw_delete`), in one place; no signal is sent, and Django's own cascades are not followed: a model that later points at `checks` or `check_hours` with Django's `CASCADE` would make the run fail at commit on its foreign key, not leave rows behind |
| `QuerySet.delete()` | public API | every row read and two signals sent for each: 15 s and 0.8 GB for a week of 500 monitors, more on the run that catches up after the roll-up was stopped |
| `DELETE` written in SQL, as the roll-up is | no private method | the table and its columns named in strings, beside the ORM filters they repeat |
| Daily partitions, dropped (option 5) | instant, no dead rows | partitions made ahead of time, which Django does not support; not needed while a week's checks go in 0.3 s |

When to revisit: a receiver that must see these deletions, or a model given a
foreign key to `checks` or `check_hours`; a Django release that changes
`_raw_delete` (the tests fail); `roll_up_checks` taking more than about 5 s on a
run that is not catching up (Celery's `succeeded in` line in the worker's log):
daily partitions, option 5.

## Amended 2026-12-03: an hour keeps status codes and causes ([ADR 0038](0038-slow-responses-and-status-codes.md))

Built by "Status codes and causes kept per hour". Each hourly row also keeps
`status_counts` (checks per status code received), `error_counts` (checks per
cause) and `passing_latency_buckets` (the latency buckets of `up` and `degraded`
checks only), written by the same single, repeatable statement, which still scans
the raw checks once. Hours rolled up before have `{}`. Retention does not change.

Measured on 1,092,000 hourly rows, 91 days of 500 monitors, each against the same
rows without the three columns (another week of checks than the 255 B of the
amendment of 2026-12-02): a row is 449 bytes where it was 244 (`pg_column_size`),
530 where it was 317 with its indexes, for checks made as `loadtest/seed.py` makes
them; 528 where it was 254, 611 where it was 327, for a check a minute with
several codes and causes. The table with its indexes went from 330 to 552 MB, and from 341 to 637
MB. The first run over a week of 1,008,000 checks takes 2.6 to 3.2 s where it took
1.7 to 2.1; a later run of one hour the same 35 to 55 ms. Options, the other
numbers and the signals: ADR 0038's amendment of 2026-12-03.

When to revisit: this note makes no choice of its own; the signals are ADR 0038's.

## Amended 2026-12-14: a check is dated when its probe starts ([ADR 0047](0047-truthful-status.md))

The sentence under "Consequences", "A check's row is written when its probe
finishes", now reads: a check is dated when its probe starts, and its row is
written when the probe finishes, at most `CHECK_TIME_LIMIT_S` (75 s) later. A
check dated in an hour can therefore arrive up to 75 s after that hour ends;
`SETTLE` (5 minutes) still covers it, so the roll-up's rule does not change.

When to revisit: if `CHECK_TIME_LIMIT_S` ever exceeds `SETTLE`.

## Amended 2026-12-25: a percentile is the nearest rank everywhere

Raw checks were read with `percentile_cont`, which interpolates between two checks;
buckets with the nearest rank. The same 20 checks, 19 of 100 ms and one timeout of
30 s, had a p95 of 1,595 ms over 7 days and 102 ms over 30, on the status page and in
the reliability report. No check took 1,595 ms. A new monitor's figure on the status
page fell from one to the other at its first roll-up, with no new check.

The bucket was not the cause: its error stays under 5%. The two definitions differ by
as much as the gap between two neighbouring latencies, which is large when slow
checks are few (an hourly monitor) or about 5% of all.

**One definition now**: the smallest latency that at least the given share of the
checks did not exceed.

| Option | Gives | Costs |
| --- | --- | --- |
| **`percentile_disc` over raw checks, the same rank from buckets beyond** (chosen) | a time a check really took over 7 days; "within 5%" is true; the same query and index | the 7-day and 30-day figures of the same checks can still differ by up to 4.9%, and by the rounding to a whole millisecond |
| Buckets in every window | the same figure in every window | 7 days loses its exact value; more code changes |
| Interpolate inside and between buckets | closer to the old 7-day figures when latencies are close together | still wrong across a gap: between 100 ms and 30 s every bucket is empty |

- `core.db.PercentileCont` is now `PercentileDisc`. No field, migration or stored row
  changes: the buckets already held what the nearest rank needs.
- With few checks the p95 is the slowest one: below 20 checks, always. Three checks of
  100, 200 and 300 ms gave 290 and now give 300.
- A 30,000 ms timeout reads as 30,982 from buckets, the middle of its bucket: within
  the 5%.
- `tests/monitors/test_p95.py` compares the two readings through the API, before and
  after the roll-up and the deletion of raw checks, for generated checks.

When to revisit: someone needs a 30- or 90-day percentile closer than 5% (narrower
buckets: a smaller `GROWTH`, which only hours summed up from then on would have, so
both would be read until the older hours and days are deleted, after 91 days and 13
months).

## Amended 2026-12-25: an open incident keeps the checks that can end it

An incident ends after a number of passes in a row stored when it opened
([ADR 0004](0004-incident-detection.md), amended the same day). A monitor checked every
minute, with an incident that needs 10 passes, is changed to once a day: ten daily passes
span nine days, raw checks were deleted after seven, and the incident never ended.

**The delete leaves, for each open incident, its monitor's newest `recovery_passes`
checks**, `invalid` ones not counted, and for a `latency` incident its newest correct
answers: a failed check says nothing about speed. For an incident of v0.2.0, which stored no number,
it leaves M.

| Option | Gives | Costs |
| --- | --- | --- |
| **Leave those few checks** (chosen) | every open incident can end; the same rows the rule reads | at most 10 rows per open incident by default; the DELETE reads `incidents` |
| Lower the requirement to what is kept | the delete does not change | an open incident's promise changes with a setting or an interval |
| Count the passes from the hourly sums | the delete does not change | an hour has no order: a failure and 59 passes look the same whichever came last |

- No figure changes: uptime reads raw checks by time, and an hour is summed up once.
- **Measured** on Postgres 16: 134 ms with 2.4 million checks of monitors checked every
  10 s, 60 incidents open and 21,600 rows to delete; 115 ms with 720,000 checks and 2,000
  incidents open; 330 ms with 60 `latency` incidents open on monitors whose last
  40,000 checks failed, the most it has to read back. It is an anti-join because `NOT IN` took 845 ms in the first case with
  half the default `work_mem`: once Postgres expects the list to outgrow that, it stops
  hashing, and the time grows with the incidents times the rows.
- The rules never count a check that the delete may have removed already, so an
  answer does not depend on when it last ran
  (`tests/monitors/test_thresholds_and_retention.py`).

When to revisit: the hourly delete takes more than 5 s in an organization
(`roll_up_checks` in the worker's log), with thousands of incidents open.

## Amended 2026-12-26: an hour keeps the time its checks stand for ([ADR 0065](0065-reports-by-time.md), part 2)

- Each hourly row also has `judged_ms`, `down_ms`, `degraded_ms` and `maintenance_ms`,
  written by the same statement. No figure reads them yet.
- **A row can have `checks` 0** in an hour that an earlier check stands for: the hour
  after a monitor's last check, or up to 24 rows a day at an interval over an hour.
- **Raw checks are kept a little longer than "Deleting" says**: also those of the
  86,410 s before the first hour not summed up, which the next run reads. On a Pulse
  that runs this matters only with `PULSE_RAW_CHECK_DAYS=1`, by ten seconds. In an
  organization where nothing was checked for a week, the last day's checks stay. One
  DELETE holds this and the rule for open incidents above.
- **After a rollback, hours are summed up again**: those v0.2.0 summed up, to measure
  their time. Only from the first hour on that still has every check its rows count, so
  the few checks kept for an open incident never replace an hour's sums.

Options, the rule and the numbers: ADR 0065. When to revisit: its signals.

## Amended 2026-12-26: the hourly job reads one hour, not the whole tables

Every hour the job read `checks` twice in full, to sum up its newest hour and to
delete its oldest, and `check_hours` three times in full, to look for rows without
their time ([ADR 0065](0065-reports-by-time.md), part 2) when there were none. Now it
finds an hour's checks monitor by monitor, in the index `checks` already has, and
`check_hours_without_time_idx`, a partial index with no entry in normal running,
answers the third question from one page.

| Finding an hour's checks | Gives | Costs |
| --- | --- | --- |
| **Monitor by monitor, by `(monitor_id, checked_at)`** (chosen) | no new index; reads what it sums up or deletes | a run that catches up is slower than a scan (below) |
| A B-tree on `checked_at` | the fastest delete, 8 ms against 27 ms | 38 MB for 1.7 million checks, and one more index written by every check |
| A BRIN index on `checked_at` | 5 ms while the table is new, a few pages | it decays: a delete leaves free pages that new checks fill, and a BRIN range never forgets its oldest value. After 8 simulated days of deleting and refilling, Postgres read the whole table again |

The old checks are deleted by `ctid`, their place in the table, which is safe because
a check is never updated.

**After a stop.** The first run does the missed hours at once, in one transaction.
500 monitors, 10,200 checks an hour, the medians of three runs (one for a week),
JIT off:

| Missed | Checks deleted | Delete before | Delete after | Sum up before | Sum up after |
| --- | --- | --- | --- | --- | --- |
| nothing | 10,200 | 0.09 s | 0.03 s | 0.16 s | 0.10 s |
| a day | 244,800 | 0.2 s | 1.2 s | 2.0 s | 2.1 s |
| 3 days | 734,400 | 0.5 s | 3.4 s | 9.0 s | 9.8 s |
| a week | 1,713,600 | 0.9 s | 9.6 s | 12 to 16 s | 16 to 22 s |

It grows with the checks to delete, about 5.6 microseconds each, and Postgres's own
memory stayed at 10 MB. After a week's stop both take about 31 s where they took 17 s.
The job has no time limit of its own to pass. It runs once an hour; a run cut short by
a restart changes nothing, and the next one starts again.

Handing Postgres the places as one array deletes a week in 3.4 s instead of 9.6 s, and
an hour in 0.01 s. Rejected: it holds every place in memory, 44 MB for that week and
about 25 bytes a check, so 500 monitors checked every 10 s would need some 760 MB after
a week's stop.

Measured on Postgres 16, JIT off, before and after in turn, on a shared development
machine: one organization of 500 monitors (1.7 million checks of 7 days, 1.09 million
hours; five runs), one of 100 (three rounds of 7), and 40 organizations with 1,425
monitors in all (two runs):

| One hourly run | Pages before | Pages after | Time in Postgres before | Time after |
| --- | --- | --- | --- | --- |
| 500 monitors | 216,600 | 89,900 | 0.54 to 0.60 s | 0.22 to 0.27 s |
| 100 monitors | 42,000 | 14,600 | 0.13 to 0.14 s | 0.05 s |
| 40 organizations | 594,000 | 202,000 | 2.3 to 2.9 s | 0.8 s |

**It needs JIT off.** Postgres compiles a statement whose estimated cost passes
`jit_optimize_above_cost`, and this one can pass it: the estimate moves with the
statistics. Then 500 monitors took 1.7 to 2.7 s, nearly all of it
compiling, where the old statements took 0.7 s.

When to revisit: a run that is not catching up takes over 5 s (daily partitions,
option 5). The partial index goes with the estimate it serves (ADR 0065, "Deferred").
