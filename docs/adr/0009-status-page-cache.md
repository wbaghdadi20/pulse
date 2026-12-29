# 9. The status page is cached by key and dropped when an incident changes

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas"), 2026-12-03 (the `maintenance` state, ADR 0038), 2026-12-14 (the release in the key, ADR 0048), 2026-12-26 (without Redis, ADR 0067) and 2026-12-27 (only what the page shows drops it; finished days from `check_days`)
- Date: 2026-11-11 (D7)

## Context

`GET /status` is public and shows, for every monitor, its state, 90-day uptime,
p95 latency and latest incidents. Building it takes four queries; one of them
aggregates every check of the last 90 days. On 500,000 checks that is about
0.4 s per request. The page is requested most when something is down, which is
also when the database is busiest.

## Options

1. **Make the query cheap instead** (daily roll-up rows, or a materialised
   view). Fixes the cause and helps the uptime endpoint too. A schema change and
   a new job; still one query per visitor.
2. **Django's `cache_page` on the view.** One line. The key is derived from the
   URL and request headers, so there is no simple way to delete "the status
   page" when an incident opens.
3. **Cache-aside under a key we choose** (chosen): look in the cache, on a miss
   build, store with a TTL, return.
4. **Build the page in a worker** on a timer and after every incident change;
   requests only read. No visitor ever waits for the queries and there is no
   stampede. More moving parts, and the page is rebuilt whether or not anyone
   reads it.
5. **HTTP caching** (`Cache-Control: max-age=15`, a CDN). Takes the load off
   Pulse entirely, but a response already handed to a browser or CDN cannot be
   taken back when an incident opens.

## Decision

`status_page.get_status_page` does cache-aside under the key `status:page`, with
a TTL from `PULSE_STATUS_CACHE_SECONDS` (default 15, 0 turns it off). What is
cached is the page as data, after the queries and before JSON rendering: the
queries are the cost.

> Replaced on 2026-11-20 by [ADR 0026](0026-schema-per-tenant.md): one page and one key for each
> organization.
>
> Replaced on 2026-12-14 by [ADR 0048](0048-soft-deleted-monitors.md): the key also names the
> release, `status:page:<release>`.

`open_incident_for` and `resolve_incident` call `status_page.invalidate()`, which
deletes the key on commit. Before commit a concurrent request would rebuild the
page from the old rows and cache that for another full TTL.

> Since 2026-12-27 an incident drops the page only when its monitor is public (amendment of
> that day).

The cache is Django's Redis backend on database 1. The broker stays on database
0, so clearing the cache cannot drop queued tasks.

## Consequences

Measured against 10 monitors, 500,000 checks and 60 incidents, gunicorn with two
workers, 2000 requests from 50 concurrent clients:

|               | p50      | p95       | throughput |
| ------------- | -------- | --------- | ---------- |
| without cache | 9,192 ms | 10,505 ms | 6 req/s    |
| with cache    | 50 ms    | 92 ms     | 718 req/s  |

- An incident opening or resolving shows on the next request, and since D8 so
  does a public monitor being created, changed, made private or deleted
  (ADR 0014). Uptime and p95 can be up to one TTL old.
- A request that read the old rows just before a commit can still store its page
  just after the delete. The page is then stale for at most one TTL.
- Stampede: when the key is missing, every concurrent request rebuilds the page.
  In the cached run above the slowest requests took 0.6 s for that reason, and
  an invalidation during an outage triggers it at the worst moment. Option 4, or
  a lock around the rebuild, would remove it. Not built.
- If Redis is unreachable the page is built from Postgres (since the amendment of
  2026-12-26; before it, `/status` answered 500).
- The cache makes the page fast; it does not make the query fast. The first
  visitor after each expiry still waits 0.4 s, and that grows with `checks`.
  Option 1 is the fix for that and composes with this one.
- The page is identical for everyone, holds no monitor URLs and, since D8, only
  monitors marked public, so one shared cached copy is safe.

## Amended 2026-11-20 (Tenancy, "Organizations and their schemas")

The page is per organization, at `/t/<slug>/status`. The cache's key function is
`django_tenants.cache.make_key`, so the key `status:page` is stored as
`<schema>::1:status:page`, one per organization, and an incident in one never
drops another's page ([ADR 0026](0026-schema-per-tenant.md)).

_Amended 2026-11-27._ Schemas are named after the organization's integer id, so
the key is `org_17::1:status:page` ([ADR 0033](0033-organization-identity-and-slug-lifecycle.md)).
An organization's id is never handed out again, so a page cached for one that is
gone can never be served as another's, even once its slug belongs to someone else.
No code changed: the key follows the schema.

When to revisit: only if [ADR 0026](0026-schema-per-tenant.md) or [ADR 0033](0033-organization-identity-and-slug-lifecycle.md) is reopened; this amendment makes no choice of its own.

## Amended 2026-12-03: the `maintenance` state ([ADR 0038](0038-slow-responses-and-status-codes.md))

A public monitor's `state` now also depends on time: it is `maintenance` while
its `maintenance_until` is ahead. A window opened, moved or ended by a `PATCH`
drops the key, as every change to a public monitor already did. A window that
ends by itself drops nothing, so the page can show `maintenance` for up to one
TTL after its end (15 s by default). `degraded` changes only when a latency
incident opens or resolves, which drops the key like any incident.

| Option | Gives | Costs |
| --- | --- | --- |
| **Nothing more: a window that ends by itself shows for up to one TTL longer** (chosen) | no code; the same staleness uptime and p95 already have | `maintenance` a few seconds after the window, with the default TTL |
| Cache the page no longer than until the earliest window end among its monitors | the state changes on time | a computed TTL, and a page rebuilt early whenever a window ends |
| A task that drops the key at each window's end | on time | a scheduled task per window, cancelled when the window moves |

**When to revisit.** `PULSE_STATUS_CACHE_SECONDS` raised above about a minute,
or a visitor reports `maintenance` shown after a window: cache the page no
longer than until the earliest window end.

## Amended 2026-12-14: the release in the key ([ADR 0048](0048-soft-deleted-monitors.md))

The key is `status:page:<release>`. While two releases serve, during a roll or
after a rollback, each reads and writes its own page, so neither serves a page
whose shape the other built. A change drops this release's page and the
previous release's (`status:page` up to 0.2.0, which had no release in the key),
so a monitor made private or deleted leaves both pages at once. A change made
through the previous release drops only its own page: this release's shows it
within `PULSE_STATUS_CACHE_SECONDS`, as a window that ends by itself does.

## Amended 2026-12-26: without Redis ([ADR 0067](0067-without-redis.md))

When Redis does not answer, the page is built from Postgres and each process keeps its copy for
5 s. The copy is used only then: with Redis back, the one cached page counts again.

| Option | Gives | Costs |
| --- | --- | --- |
| Build it for each request | nothing to keep | the 90-day queries for every visitor, when most of them come |
| **A copy per process, 5 s** (chosen) | one build in 5 s per process | an incident another process opens shows up to 5 s late |
| A copy for `PULSE_STATUS_CACHE_SECONDS` | fewer builds | an incident up to 15 s late, or more: no process can drop another's copy |

**When to revisit.** As ADR 0067.

## Amended 2026-12-27: only what the page shows drops it

The page's `generated_at` moves with every build. Any incident dropped the page, and so did
any change to a public monitor, so outsiders could tell when something they are not shown had
happened.

| Option | Gives | Costs |
| --- | --- | --- |
| Drop it at every incident and change, as before | no rule to keep | outsiders see that something happened; a build each time |
| Take `generated_at` off the page | nothing to read there | a field of the public API goes; the build each time stays |
| Judge by the monitor the caller read before | no lock | one published at that moment can stay `down` after its incident ended, for up to one TTL |
| **Judge by the monitor's row, locked** (chosen) | a private monitor moves nothing, and one published a moment before counts | below |

An incident drops the page only when its monitor is public. A change to a public monitor drops
it only when it touches the name, the visibility, the interval (it decides `unknown`) or the
maintenance window; any change of the window counts, also one the page does not show, such as
its end. Creating, deleting and restoring a public monitor drop it as before.

What it costs: ending an incident takes one more query, which locks the monitor's row to the
end of that short transaction, as opening one already did. It waits for a change of the same
monitor under way, and the scheduler leaves the monitor to its next tick meanwhile. The lock
order is the deletion's, the monitor then the incident. And a new field on the page has to be
named in `_shown_on_the_page` (`monitors/services.py`), or its changes show up to one TTL late.

**When to revisit.** The page shows another field of a monitor, or incidents are seen to end
late because they wait for the monitor's row.

## Amended 2026-12-27: finished days come from `check_days`

The page's uptime, maintenance and coverage are shares of time
([ADR 0065](0065-reports-by-time.md), part 2). They were added up from every hour of 90 days
of every public monitor: 2.2 million rows for 1,000. Pulse writes those rows hour after hour,
so on disk one monitor's rows are far apart, and reading them monitor by monitor touches
nearly one page for each row. In memory that is slow; when the table is larger than
Postgres's memory it is a read from disk each time. v0.2.0 counted checks, in one pass over
the table.

| Option | Gives | Costs |
| --- | --- | --- |
| All hours of 90 days, as before | one source | 23 to 25 s for 1,000 public monitors with 1 GB for Postgres |
| Read the hours in the order they lie on disk | works without stored days (43 s became 20 s) | still every row; Postgres sorts 2.2 million of them; a second shape of a statement every other reader shares |
| **Finished days from `check_days`, hours and checks for the rest** (chosen) | 0.8 s; the days are stored for the reports already | a second way to read the same time, held equal to the first by tests on random histories |
| A row for each monitor, kept up to date by the hourly job | the fastest read | a table and a job for one page; the last hour still comes from checks |

A build (`monitors/status_figures.py`) asks once how far days are stored and takes those days
from `check_days`. The hours before the first whole day of the window and after the last
stored one come from `check_hours`, and what is not summed up yet from `checks`. How far hours
are summed up is read inside each statement that uses it, so the hourly job may store days,
sum up hours and delete checks during a build, and no figure moves.

- **A day not stored yet** is read from its hours, as before: yesterday until the first hourly
  run after midnight, and every day after an upgrade from v0.2.0 until the hourly job has
  stored it. With no day stored the build is as slow as before.
- **A day nobody was monitored on** has no row and counts no time.
- **A check made while its monitor was deleted** counts in nothing, as below.
- **A check saved after its day was stored** is not in the day (ADR 0055), so not on the page,
  which then agrees with the report. Before, it was not on the page either once its hour was
  summed up. After hours without any check in the organization it was: they stay open until the
  next check. It takes a check saved a day late, which does not happen in normal operation.
- With `PULSE_RAW_CHECK_DAYS` at 90 or more the p95 is exact, read from every check, and that
  part of the build is as long as it was.

Measured with 91 days of hourly rows, checks every 30 s, rows on disk in the order the hourly
job writes them, and every finished day stored. Two rounds in turn on a development machine; each
figure is a round's median, of three builds with 1 GB and two with 4 GB, but one build a round
where marked *:

| Public monitors, memory of Postgres | v0.2.0, checks counted | Hours of 90 days | Finished days stored |
| --- | --- | --- | --- |
| 200, 1 GB | 0.47 to 0.48 s | 0.85 to 1.0 s | 0.17 to 0.19 s |
| 1,000, 1 GB | 3.1 s | 23 to 25 s * | 0.75 to 0.81 s |
| 1,000, 4 GB | 1.5 s | 4.2 to 4.5 s | 0.74 to 0.76 s |

The first build after a start, with nothing of it in memory, took 2.4 to 3.0 s for 1,000 with 1 GB.
Before any day is stored: 5 s for 200, 43 s for 1,000 with 1 GB, 15 s with 4 GB.

### Checks made while a monitor was deleted

Only the previous release makes them, during a roll or after a rollback, and they show once the monitor is restored. They
stand for no time. In the p95 they counted or not by which days a run of the hourly job had stored together: the same
history gave 351 ms when the days were stored one by one, and 8,974 ms when 31 were stored after the restore. The uptime
endpoint said 8,974 ms each time.

| Option | Gives | Costs |
| --- | --- | --- |
| Count them always | each check made is in the figures | a day would have to be stored for each deleted monitor someone may restore; the report counts checks of monitors that did not exist; they are of time that is in no share |
| Leave them out when a day is stored | days no longer depend on the runs | the uptime endpoint and the hours of today still count them |
| **Leave them out when an hour is summed up, and give a day nobody monitored no row** (chosen) | one answer from the page, the report and the endpoint's long windows, whenever the job ran | the hourly statement decides it for every hour it sums up: 0.58 to 0.62 s for an hour of 1,000 monitors checked every 30 s, 0.58 s before |

It goes by the hour, as a day's counts do: a check in the hour of the deletion or of the restore counts. Hours v0.2.0 summed
up are summed up again without them while their raw checks are kept (ADR 0065, part 2). What is left: a window short
enough to be read from the raw checks still counts them, on the uptime endpoint, and so does the page for the last
hour or two, or for the whole window's p95 with `PULSE_RAW_CHECK_DAYS` at 90 or more; and hours v0.2.0 summed up, whose raw
checks are gone, still count on the endpoint, never in a stored day. So does a check dated in the hour before its monitor's
creation, by a v0.2.0 worker whose clock is behind: it is in its hour, not in its day.

**When to revisit.** A build takes over a second with days stored: the p95's buckets are then
the largest part, and could be kept as sums of a month.
