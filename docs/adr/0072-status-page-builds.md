# 72. Who builds the status page, and what the others get meanwhile

- Status: accepted, built 2026-12-27
- Builds on: [ADR 0009](0009-status-page-cache.md) (the page is cached by key),
  [ADR 0010](0010-check-deadline.md) (places), [ADR 0061](0061-deleted-organizations.md)
  (a deleted organization's page), [ADR 0065](0065-reports-by-time.md) (stored days, and
  how long a request may keep a process)

## Context

`GET /t/<slug>/status` is public and not rate limited. Its page is kept for 15 s. When it had
expired, or an incident had dropped it, every request built it again, each in an API process
of its own. With two processes, two visitors of a large organization stopped the whole API:
no login, no other organization, `/health` unanswered until both pages were built.

Measured on the built image, two processes, 512 MB without swap, a container each for
Postgres 16 and Redis 7, 90 days of hourly rows, 24 a day. One run each on a shared machine:
read them as sizes.

| Public monitors | One build | Longest wait of `/health`, two visitors |
| --- | --- | --- |
| 50 | 0.2 s | 0.1 s |
| 200 | 0.7 s | 0.4 s |
| 1,000 | 3.1 s | 2.8 s |
| 5,000 | 15.7 s | 14.4 s |

The memory of a build is another change (one row for each monitor, not one for each day). It
made no build faster.

## Options

### What a build reads

| Option | Gives | Costs |
| --- | --- | --- |
| All hours of 90 days, as before | one statement | the time above |
| **Finished days from `check_days`, hours and checks for the rest** (chosen) | in the trial 0.4 s instead of 3.2 at 1,000 monitors, 2.1 to 2.5 s instead of 18 at 5,000 | a second way to read the same time, held equal to the first by tests |
| A row for each monitor, kept up to date by the hourly job | the fastest read | a table and a job for one page; the last hour still comes from checks |

### Who builds, and what the others get

| Option | Gives | Costs |
| --- | --- | --- |
| Everybody builds, as before | nobody is refused | the API stops |
| One builds, the others wait up to 0.5 s | most get the new page | they wait in the only other process, one after the other: ten visitors kept `/health` waiting 2.5 s, the whole build |
| **One builds, nobody waits: the others get the page before, or a 503** (chosen) | in the trial, ten visitors of 5,000 monitors kept `/health` waiting 0.05 s without a page before, 0.4 s with one | a page out of date for the time of a build; a 503 when there is none |
| A worker builds every page on a timer | no visitor builds | pages nobody reads are built too, in the processes that run the checks |
| The page in pages, or a limit on public monitors | bounds the work itself | a change of the public API, or a rule about customers' plans. Either can still come |
| Refuse a page above a size | simple | an organization loses its page |

### The lock

| Option | Gives | Costs |
| --- | --- | --- |
| A Redis lock with a lifetime | no query | a build longer than the lifetime is no longer alone, a dead one blocks until it ends, and without Redis there is none |
| **A Postgres session lock for each organization** (chosen) | ends with its connection, however the process dies; holds without Redis | two short queries for each build |

### How a page is withdrawn

A build reads for seconds. A monitor made private during it is on the page it then stores.

| Option | Gives | Costs |
| --- | --- | --- |
| Delete the page, as before | simple | the build stores it again |
| Ask Postgres whether everything on the page is public now | trusts no cache | a monitor made private and public again passes, with the incidents that making it private took off |
| A counter in Redis | a build that began before is told | a counter that is lost starts again, and can come back to a value an old page has; Redis failing at the commit misses one |
| **A count in Postgres, written by triggers** (chosen) | in the commit itself, whoever writes the row, the previous release included; it never goes back | a table of one row and two triggers; two withdrawals in one organization at once wait for each other |
| **And a random token in Redis** (chosen, beside it) | a page still fresh is dropped without asking Postgres; a lost token matches no page | two keys more |
| Read that count for every request | nothing left of the known limit below | a query for each visit, which ADR 0033 and ADR 0009 avoid |

## Decision

**A build** (`monitors/status_figures.py`) reads once how far days are stored, and takes those
days from `check_days`. The hours before the first whole day and after the last stored one
come from `check_hours`, and what is not summed up yet from `checks`. How far hours are
summed up is read inside each statement that uses it. So the hourly job may store days, sum
up hours and delete checks during a build, and no figure moves. With no day stored it reads
hours only, as before.

**A count in Postgres**, `status_page_withdrawals`, one row in each organization's schema. It
goes up by one in the transaction that takes something off the page for good: a public
monitor made private, deleted, removed or renamed (triggers on `monitors`, migration
`monitors` 0046), or the organization deleted. Coming back does not take one away.

**Two tokens in Redis** (`monitors/status_page.py`), random, in keys every release shares:

- `status:generation` is replaced when something shown must no longer be seen: a monitor made
  private or deleted, an organization deleted, restored or purged. A deleted organization's is
  a marker, and answers 404.
- `status:change` is replaced when the page is only out of date: an incident opened or
  resolved, any other change of a public monitor.

A page is stored with the tokens and the count it read **before** it read anything else. Then:

1. A page of another generation, or with no generation to compare, is never served.
2. A page of this generation, of this change, stored less than `PULSE_STATUS_CACHE_SECONDS`
   ago is answered as it is, with no query.
3. Otherwise the request asks for the organization's lock. The one that gets it looks in Redis
   again, and builds. The others get the page out of date at once. Without one they get a
   `503` with `Retry-After: 1`; the live page asks again after it.
4. Before a page out of date is answered, and before a new one is stored, Postgres is asked
   whether the organization is active and the count is still the page's. If not, the page is
   not answered, not even to whoever built it.

Rule 4 does not trust Redis: it holds when a withdrawal never reached it, or was made through
the previous release, which knows no tokens. And it cannot be undone: it holds when the
monitor is public again, or the organization restored, by the time of the answer.

**A build's time** is bounded as a report's: half a second in any process, one second for an
organization in each five, then one of the places of `core/places.py`, for 20 s at most. With
no place free, or past the 20 s, its visitor is answered as the others in rule 3.

A page out of date is kept 26 s after it is no longer fresh: 5 s until a live page asks again
and starts the build, and the longest build, 20.5 s. A page older than that was asked for by
nobody, so a first visitor after a quiet hour gets a new page and never an old one.

**Without Redis** nothing is kept: one request at a time builds, in a place, and the others
get the 503.

## Trade-offs and known limits

- After an incident, a visitor who asks during the build still sees the page before it. That
  lasts as long as the build.
- A first visitor, or one after a withdrawal, can get a 503 while the page is built.
- Two pages, one before and one after, may be answered in either order to a visitor whose
  requests overlap. `generated_at` says which is newer.
- **Redis failing exactly when a withdrawal commits, and answering again within
  `PULSE_STATUS_CACHE_SECONDS`**: the token is not replaced, and a page still fresh is shown
  until it is not, 15 s by default. Rule 4 stops it there. A withdrawal through the previous
  release has the same limit (ADR 0009, amended 2026-12-14). This is all that remains.
- A build over half a second takes a place. With two processes there is one, which "check
  now" and long reports of every organization need too: while it is taken they answer 429. A
  large page whose incidents change often is built often, so it can hold the place often.
  How often is not measured yet.
- With `WEB_CONCURRENCY=1` a build stops the API until it ends.
- The work still grows with the public monitors. Past what 20 s can build, the page is not
  renewed: visitors get a 503.
- A check saved after its day was stored is not in the day (ADR 0055), so not on the page.
- The p95 is within 5% of the exact one, as before. With `PULSE_RAW_CHECK_DAYS` at 90 or more
  it is exact, read from every check, and the build is as long as it was.
- After an upgrade from v0.2.0 the builds are no shorter until its hours have their time, and
  days inside the window are stored: 1,000 public monitors took 20 s while they waited, 6 s
  after. A page that takes over 20 s then answers 503, where before it was slow and held an
  API process. The three hourly runs that end it can be made at once
  ([the upgrade note](../upgrade/from-v0.2.0.md#database-and-migration)).

## When to revisit

- `status_build_refused` or `status_builds_at_once` in the logs on most days: builds need more
  than half a second and find no place. Raise `WEB_CONCURRENCY`, or build in a worker.
- `checks_now_at_once` or `long_reports_at_once` refusals while one organization's page is
  built: let that organization's page rest after a long build.
- `status_build_stopped` in the logs: a page takes more than 20 s.
- An organization with more than about 5,000 public monitors: the page in pages, or a limit.
- 503s on `/t/<slug>/status` other than in the seconds after a start, a public monitor made
  private, renamed or deleted, or a loss of Redis.
