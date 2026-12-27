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

### The place a long build takes

With two processes there is one place, for "check now", slow lookups and long reports of every
organization too.

| Option | Gives | Costs |
| --- | --- | --- |
| A build as soon as the page is out of date | the newest page | with an incident opened or resolved every 2 s at 5,000 monitors, the place was held nearly always: 55 of 61 "check now" of another organization were refused |
| Builds never take the last place | the place is always there for the others | with two processes, the default, no large page is ever built |
| A check now stops a running build | the others never wait | a page is never finished while checks keep coming; its work is thrown away |
| A worker makes long builds | no place needed | they wait in, and hold up, the processes that run the checks; a page kept for the visitor to come back to |
| **A rest three times as long as the build held its place; and where there are several places, builds leave the first alone** (chosen) | an organization's page has a quarter of a place's time at most, whatever happens to its monitors | an incident shows later on a large page: by up to four times its build |

A quarter, because that is what a page of 5,000 monitors takes by itself: 5 s for each 15 s it
is current. Incidents then make it no dearer.

### What is kept in memory

| Option | Gives | Costs |
| --- | --- | --- |
| The page as objects, as before | nothing new | 10 MB for each visit to 5,000 monitors, a 304 included, and Python frees them only when its garbage collector runs: up to 12 in a process |
| More memory for the API | no code | every installation pays, and the copies still pile up |
| **The page as the JSON that is sent** (chosen) | 3 MB, freed when the answer is sent; not written out again for each visitor | the view drops what refers to it, which Django REST framework keeps |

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

**After a build in a place the page rests** for three times as long as the place was held
(`status:rest`): whoever asks meanwhile is answered as the others in rule 3. Builds of half a
second in any process need no rest. A page withdrawn is built at once, rest or not: there is
nothing to show. After a build stopped at 20 s nobody starts another for a minute, page or no
page: it would be stopped too. Where there are several places, builds never take the first one.

A page out of date is kept 26 s after it is no longer fresh and its rest is over: 5 s until a
live page asks again and starts the build, and the longest build, 20.5 s. A page older than
that was asked for by nobody, so a first visitor after a quiet hour gets a new page and never
an old one.

**Without Redis** nothing is kept: one request at a time builds, in a place, and the others
get the 503. Nor is there a rest.

## Memory

Measured in one process, with 5,000 public monitors: 102 MB at rest, 150 MB at most while it
builds beside the page before, and no more from visit to visit. As objects it was 224 MB. So a
build needs about 10 KB for each public monitor.

With two processes the container's sum is: 50 MB for gunicorn, and for each process 102 MB and
10 KB for each public monitor of the largest page, which it may keep after a build. A login
adds 100 MB (argon2), in the other process since only one builds. At 5,000 that is
50 + 2 × 150 + 100 = 450 MB. By this sum 512 MB (`PULSE_API_MEMORY`) is full at about 8,000
public monitors in one organization. That is calculated; the largest page measured has 5,000.

## Measured

The built images, one API container of two processes, 512 MB without swap, Postgres 16 and
Redis 7 in containers of their own, 90 days of hourly rows with all finished days stored.
"Before" is the page with its sums made in Postgres and everybody building.

One visitor, then ten at once, with nothing in the cache:

| Public monitors | One build before | Now | Longest `/health` with ten, before | Now |
| --- | --- | --- | --- | --- |
| 200 | 0.4 to 0.5 s | 0.2 to 0.3 s | 0.3 s | 0.01 s |
| 1,000 | 2.2 s | 1.2 to 1.3 s | 2.2 s | 0.05 s |
| 5,000 | 14.8 to 14.9 s | 5.1 to 6.4 s | 17.7 s | 0.05 s |

Now one of the ten gets the page and nine a 503, half of them within 0.2 s; before, all ten waited for it.

A minute with 5,000 public monitors, ten live pages and one incident opened and resolved:

| | Before | Now |
| --- | --- | --- |
| Longest wait of `/health` | 17 to 25 s | 0.09 s |
| Another organization's requests, 95% within | 16 to 17 s | 0.035 s |
| Highest memory, of 512 MB | 417 to 512 MB | 246 to 271 MB |
| Processes killed for memory | none in 2 runs | none in 3 runs |

With one build at a time but the page still kept as objects, a process was killed in each of
three such runs.

Another organization's "check now", once a second for a minute beside three live pages, how
many of 61 were refused:

| The large organization | Without a rest | With it |
| --- | --- | --- |
| 5,000, an incident opened or resolved every 2 s | 55 | 17 |
| 5,000, no incidents | 14 | 16 |
| 1,000, no days stored, an incident every 2 s | 40 | 14 |
| 3,000, no days stored, an incident every 2 s | 55 | 22 |

The last is above a quarter because that minute held two builds of 11 s with one rest between.
The runs with the rest were made while other work used about six of the machine's 16 cores.

## Trade-offs and known limits

- After an incident, a visitor still sees the page before it while the next is built, and
  while the page rests: four builds at most. That is about 5 s with 1,000 public monitors,
  20 to 25 s with 5,000, and grows with their number, up to 80 s for a build of 20 s. The
  incident itself, its alerts and the API are not late.
- A first visitor, or one after a withdrawal, can get a 503 while the page is built.
- Two pages, one before and one after, may be answered in either order to a visitor whose
  requests overlap. `generated_at` says which is newer.
- **Redis failing exactly when a withdrawal commits, and answering again within
  `PULSE_STATUS_CACHE_SECONDS`**: the token is not replaced, and a page still fresh is shown
  until it is not, 15 s by default. Rule 4 stops it there. A withdrawal through the previous
  release has the same limit (ADR 0009, amended 2026-12-14). This is all that remains.
- A build over half a second takes a place. With two processes there is one, and "check now"
  and long reports of every organization answer 429 while it is taken: with one large page a
  quarter of the time at most. The rest is each organization's own, so four large pages can
  still fill the only place. With three processes one place is never a build's.
- A withdrawal ends the rest. A member who keeps renaming public monitors of a large page
  keeps the place busy while somebody looks at it, as one can with "check now" (ADR 0010).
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
- `check_now_refused` or `long_report_refused` with `place` `process` on most days, with
  several large status pages: three processes, or one rest for all builds together.
- `status_build_stopped` in the logs: a page takes more than 20 s.
- An organization with more than about 5,000 public monitors, the most measured (512 MB is full
  at about 8,000 by the sum above): the page in pages, or a limit.
- 503s on `/t/<slug>/status` other than in the seconds after a start, a public monitor made
  private, renamed or deleted, or a loss of Redis.
