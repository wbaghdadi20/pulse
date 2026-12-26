# 9. The status page is cached by key and dropped when an incident changes

- Status: accepted, amended 2026-11-20 (Tenancy, "Organizations and their schemas"), 2026-12-03 (the `maintenance` state, ADR 0038), 2026-12-14 (the release in the key, ADR 0048) and 2026-12-26 (without Redis, ADR 0067)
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
