# 9. The status page is cached by key and dropped when an incident changes

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas"), 2026-12-03 (the `maintenance` state, ADR 0038), 2026-12-14 (the release in the key, ADR 0048) and 2026-12-27 twice (only what the page shows drops it; who builds, ADR 0072)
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

`open_incident_for` and `resolve_incident` call `status_page.invalidate()`, which
deletes the key on commit. Before commit a concurrent request would rebuild the
page from the old rows and cache that for another full TTL.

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
- If Redis is unreachable `/status` answers 500: cache errors are not swallowed.
  Redis is already required as the broker; with a separate cache instance the
  page should fall back to building directly.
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

## Amended 2026-12-27: one build at a time ([ADR 0072](0072-status-page-builds.md))

The page is still cached under a key of its own for `PULSE_STATUS_CACHE_SECONDS`. What this
ADR says of a miss no longer holds:

- **The stampede is gone.** One request builds; the others get the page before, or a 503.
- **A change deletes nothing.** It replaces a token the page was stamped with. A page built
  from the old rows is stored as out of date, or not at all when what it shows was withdrawn.
- **Without Redis the page is built from Postgres**, one build at a time, and not a 500.
- **`0` keeps no page as current**: every request that gets the lock builds, and those beside
  it still get the page before.
