# 69. Fairness between organizations: a few checks at once each

- Status: accepted, built 2026-12-26; the number and _Alone_ changed 2026-12-27
- Builds on: [ADR 0008](0008-one-check-per-interval.md) (one check per interval),
  [ADR 0021](0021-early-ack-and-grace-period.md) (early acknowledgement),
  [ADR 0026](0026-schema-per-tenant.md) (the tick visits every organization),
  [ADR 0058](0058-readiness-and-pipeline-health.md) (the `scheduler` container)

## Context

Every organization's checks run on one queue, taken by the processes of `worker`. A
check holds its process until its target answers or its `timeout_s` ends, 30 s at most.
One organization with 50 monitors on a server that hangs therefore took every process,
and everyone else's checks waited behind its own. A late check is a late alert.

Limits on the number of monitors or on the interval don't bound this: what runs out is
the time of a process.

## Decision

**While others are active, an organization runs at most 2 checks at once
(`PULSE_CHECKS_PER_ORGANIZATION`), and never more than half of the worker's processes. An
organization that is alone gets every process.** The rest stay due and wait behind their
own organization's checks, not behind anyone else's.

- **A slot is held from the claim to the end of the check** (`monitors.check_held_until`).
  The claim counts the organization's held slots and claims the monitors due longest
  into the free ones, one claim at a time per organization (an advisory lock).
- **A check that ends passes its slot on** to its organization's next due monitor, in the
  same transaction. The tick starts the work and is the safety net.
- **A monitor stays due until its check starts.** The start moves `next_check_at`, and
  only while the monitor is due and holds a slot. A lost message loses no check, and a
  second message for the same due time checks nothing.
- **A slot that runs out makes its monitor due again.** Nothing freed it: the message was
  lost, or the check's process was killed. The monitor is checked again within about
  95 s, not an interval later. A check that could not write its result, stuck behind a
  lock or cut off by a restart of Postgres, is made again after the same time, and its
  slot passes on meanwhile. After any other error, a mistake of Pulse's own that would
  come back every time, the monitor waits for its next interval.
- **A result and what it decides are saved together**, in one transaction that locks the
  monitor first: a failed check is never there without its incident rules having run.
- **The statements of Celery's processes end after 10 s** (`statement_timeout`): _What a
  stopped statement leaves_.
- **The tick queues nothing while 5,000 messages wait.** `expires` does not take a
  message out of Redis, only a worker does: with the worker down, held slots end, are
  claimed again and add messages until Redis is full. The tick claims in every
  organization or in none, so that those it visits last are not the ones left out.
- **The tick comes every 5 s**, not 10: a check waits for a tick before anything else.
- **How late each check started is kept** on the monitor (`check_lateness`).
- **Who is held back is said**: once in 5 minutes for each organization in `scheduler`'s
  log, and in all to the metrics token's holder in `/ready/pipeline` (`held_back`). Held
  back: its share is in use, and a due check has waited more than 10 s behind it.

The cap protects everyone else, so it is not one of an organization's limits
(`limits_of()`, [ADR 0039](0039-limits-as-data-and-api-keys.md)): those may one day differ
by organization or be sold, and a number that can be raised for one protects nobody. The
operator sets it for the installation; half of the processes is a rule in code
(`monitors/shares.py`).

## Options

### What bounds an organization

| Option | Gives | Costs |
| --- | --- | --- |
| **A cap on checks at once, in the claim**, chosen | one organization holds a known share of the processes, whatever its targets do | one with many monitors on slow targets falls behind itself |
| A queue per organization | separation in the broker | thousands of queues, which neither Celery nor Redis is built for; the processes are still shared |
| A shorter timeout | each hanging check costs less | no bound: twice the monitors cost the same again; slow but healthy targets fail |

### How high the cap is

A process that was given away can't be taken back: a running check ends when its target
answers or its timeout does. So the cap is fixed before anyone hangs, and one sum says what
it is worth:

> **organizations that may hang at once = (processes − processes the others need) / cap**

The others need _checks a second × 0.075 s_ (_Measured_), more if their targets take more
than 50 ms.

| Processes | Others at 25 checks/s (need 1.9) | Others at 67 (need 5) | Is 2 right there? |
| --- | --- | --- | --- |
| 4 | 1 | too few processes at any cap | just, with nothing in reserve |
| 8 | 3 | 1 | yes |
| 12 | 5 | 3 | yes |
| 24 | 11 | 9 | too careful: 5 still survives 4 and 3, and gives a big organization 2.5 times as much |

| Option | Gives | Costs |
| --- | --- | --- |
| **A setting, 2 by default, at most half of the processes, at least 1**, chosen | the default protects from 2 processes on; an operator who knows the others' load and wants to give more follows the sum | one more setting; _The price_ |
| 5, at most half (this ADR until 2026-12-27) | a big organization gets 2.5 times as much | half survives exactly one hanging organization, on a host of any size. With three hanging, the others' checks were 33 s late, and 91 s when they hang for 30 s (measured) |
| 1 | the most organizations may hang | half the share, for 0.6 s less lateness on 4 processes (measured: 5.2 and 5.4 s, against 5.9 twice) |
| No cap: a free process goes to the organization with the fewest running | no number to choose, and nothing idle | the others wait for a timeout to end: 13 s late with timeouts of 10 s, 31 s with 30 s (measured) |
| Recognize slow organizations and hold only them back | healthy big ones are not held back | they take every process before they are recognized: 32 s late with timeouts of 30 s (measured) |
| Work the share out from who has no free slot | nothing to set | tried twice: the share decides who has no free slot, so it swings or stays at 1 |

The setting can't be worked out in code: it knows the processes, but neither what the
others need nor how many hanging organizations the operator wants to survive.

### Alone

A cap of 2 on an installation with one organization would keep most of the worker idle.

| Option | Gives | Costs |
| --- | --- | --- |
| **Every process, while nobody else has a check running or due within 90 s**, chosen | an installation of one organization works as without a cap; what was lent is back before the others need it | it ends completely as soon as someone else is active: a cliff |
| Always the cap | simple | with 20 of its 200 monitors hanging, the others of the same organization were 34 s late on 10 processes, against 6 (measured) |
| Lend what the others leave over | no cliff | the one that hangs takes it, and the others wait for a timeout: the option _No cap_ above |

- **How it is known.** Only the tick visits every organization. It counts who has a check
  running or a monitor due within 90 s; if that is one, it notes its name in Redis
  (`pipeline:checks:alone`), and every claim reads it.
- **In doubt, the cap.** The note ends after 15 s, three ticks, counted from the tick's
  first look. A tick that fails in one organization writes none. Without the scheduler or
  without Redis nobody is alone. With the scheduler stopped that is right too: nobody
  sees any more whether someone else has become active, so an older answer is no safer for
  being kept. The organization falls to the cap, its checks get later, and
  `/ready/pipeline`'s `scheduler` fails (_Consequences_).
- **90 s** is the longest a check can last, 75 s, and the 15 s a note can live: a check
  started on the note's last second has ended before anyone else is due. 75 s is Celery's
  kill. A target that sends its headers byte by byte reaches it whatever the timeout
  ([ADR 0010](0010-check-deadline.md)), and whoever creates the monitors chooses the
  targets. A test holds the numbers together. Looking 60 s ahead, the others' checks
  started up to 14 s late behind such targets; with 90 s, never over 4.7 s (simulated over
  two days, 4 and 8 processes).
- **What was lent and still waits for a process is asked again before it starts.** A long
  job, the roll-up or the purge, can keep it waiting for up to 90 s, and someone else may
  be active by then. It then gives its slot back, and its monitor stays due.
- **Someone else's monitor every 90 s or oftener ends it for good.** One every 2 minutes
  leaves 21% of the time, one every 5 minutes 68%, ten spread over 5 minutes none, one an
  hour 97%, ten an hour 76% (the same simulation).
- **It tells a member whether anyone else is active.** Whoever counts how many of its own
  checks reach its own target at once learns it, and with one other organization whose
  monitors are rare, when those are due, 90 s ahead: no name, no target, no result.
  Accepted, since hiding it means giving up _Alone_ (SECURITY.md).
- **A new organization can't be foreseen.** While another has every process busy, its first
  checks wait for one to end, once: at 8 processes and checks of 15 to 30 s, 5 s typically,
  10 s at p95 and 18 s at most; at 4 processes and checks of 30 to 60 s, 9, 27 and 40 s
  (simulated, 400 arrivals each). The note names the organization, so the new one does not
  take what was lent to the other.
- **The other work on the worker's queue** (mails of accounts and invitations, the roll-up)
  waits for a process too while an organization alone has them all: one check's time at
  most, as slots and processes are equal in number.

### The price

- **A big, healthy organization with slow targets is checked less often while others are
  active.** 100 monitors every 30 s whose targets take 2 s need 6.7 processes. They get 2,
  so each is checked about every 100 s. Outages there are found later, and the reports show
  the gaps as unknown time, never as an outage.
- With targets that answer in 50 ms, 2 processes make about 27 checks a second: 800
  monitors at 30 s lose nothing.
- **Being no longer alone is sudden**: on 8 processes, from about 107 fast checks a second to
  27, when a second organization creates its first monitor.
- The operator sees it in `held_back` and in the log, not only from the customer. The cure
  is a higher setting, with the processes the sum asks for.

### What the cap counts

| Option | Gives | Costs |
| --- | --- | --- |
| **Checks claimed and not ended**, chosen | the queue holds a few messages per organization, so nobody's checks wait behind 50 of another's | a slot is held while its message waits |
| Checks started and not ended | a slot is held only while a process works | between two ticks the count is still 0, so every due monitor is claimed and queued: the cap holds nothing back |

### When a free slot is used again

| Option | Gives | Costs |
| --- | --- | --- |
| **At the end of the check, and at the tick**, chosen | an organization's rate follows its targets' speed | one claim more per check |
| At the tick only | nothing new | 5 checks per 10 s is 30 a minute. An organization of 20 monitors at 30 s needs 40, so it falls behind with every target healthy (simulated: p95 40 s late, against 10 s) |

### When the monitor moves to its next interval

| Option | Gives | Costs |
| --- | --- | --- |
| **When the check starts**, chosen | a lost message, a killed process or a stuck statement before the start leaves the monitor due | two messages can exist for one due time; the start lets one through |
| At the claim, as before | one message per interval | what is lost between claim and start waits a whole interval, up to a day |

### An index on the held slots

| Option | Gives | Costs |
| --- | --- | --- |
| **None**, chosen | freeing a slot can stay within the row's page (a HOT update) | the count reads all of the organization's monitors |
| A partial index on `check_held_until` where not null | the count reads the held ones only | written at every claim, start and end, and none of those updates is HOT any more |

Measured on Postgres alone, 20,000 checks one after the other (claim, start, end, each
with its count), two runs each:

| Monitors in the organization | Without | With the index |
| --- | --- | --- |
| 20 | 0.18, 0.16 ms per check | 0.18, 0.17 ms |
| 200 | 0.19, 0.19 ms | 0.19, 0.19 ms |
| 1,000 | 0.28, 0.25 ms | 0.19, 0.18 ms |

At 1,000 monitors the index saves a tenth of a millisecond on a check that takes tens of
them, and the table took twice the space (1,840 kB against 888 kB).

## What a stopped statement leaves

| Work | Stopped after 10 s, behind a lock |
| --- | --- |
| A check, before its start | still due |
| A check, after its request | nothing saved. Due again when its slot would have run out, or at its next interval if that is sooner |
| The tick | that organization's claim is not made; the next tick makes it |
| A delivery or a ping | before the request, nothing was sent. After it, the attempt stays `sending` until its lease ends and is made again: at least once, as when a worker is killed ([ADR 0054](0054-delivery-per-destination.md)). A ping is asked for again |
| A mail | before it is sent, tried again on the schedule of a relay that does not answer; an invitation stuck at every try ends `not_sent` ([ADR 0050](0050-mail-that-carries-a-token.md)). Once the relay took it, it is not sent again: its record stays `sending` ([ADR 0045](0045-outgoing-email.md)). An invitation whose own row is stuck after that stays `queued`; its link works |
| The daily deletions in `public` (sessions, account events, recovery proofs, reset links, mail records) | they delete 10,000 rows a statement, each part kept, so the next night has less to do |
| The roll-up and the purge | their statements are long by design: an hour, set by themselves |

## The numbers

| Number | Where it comes from |
| --- | --- |
| 2 checks at once, at most half of the processes | _How high the cap is_, and _Measured_. An assumption is in it: that surviving 2 or 3 hanging organizations is enough. To check it: `held_back.organizations` stays under what the sum gives |
| 90 s ahead, and 15 s for the note | _Alone_ |
| 10 s, held back | the lateness this ADR promises everyone else at p95 |
| 5 minutes between two lines about one organization | 288 lines a day for each at most, instead of 17,280 with one a tick: an assumption about what is still read, nothing depends on it |
| 90 s, how long a slot is held | the Redis lock's life (ADR 0008), counted from the claim and again from the start: a killed check's slot and lock end together. A test holds the two equal |
| 10 min, how long a message may wait and still start | the wait is at most (organizations hanging × cap × timeout) / processes: 10 min is 240 organizations hanging at 10 s on 8 processes. It must be longer than the 90 s: with messages that ended with their slot, the simulation with 40 organizations hanging never reached some healthy ones; with 5, 10 or 20 min every one was checked, equally often. A monitor claimed again leaves its earlier message queued, so at most 7 messages wait per slot |
| 5,000 messages, a full queue | more than two messages for each slot of 1,000 organizations, the most this design is for (_When to revisit_), so normal work never reaches it: the longest queue measured was 487 with 101 organizations and a cap of 5 |
| 10 s, a statement | an assumption with a wide margin: the longest statement of a check, a claim or a delivery in 41 load test runs took 0.06 s. To check it: a `canceling statement due to statement timeout` line in `worker` with no lock held elsewhere means a statement needs longer |
| 10,000 rows, a part of a daily deletion | 57 ms a part on a table of a million account events (157 MB), and 10 ms to find that none is left among 500,000, both in memory (2026-12-26). A part reads the whole table at worst: at an assumed 200 MB/s from disk, 10 s is a table of 2 GB, about 13 million account events. To check it: the task's time in `worker`'s log |
| 5 s, the tick | with one every 10 s, checks started 12.8 s late at p95 with nobody hanging and processes free; with 5 s, 4.7 s. A tick over 101 organizations takes 0.6 s, 0.8 s at most |
| 1 s, waiting for a lock in a claim | unchanged (ADR 0026) |
| 75 MiB for each process of `worker` | measured 2 to 4 minutes after the start: 290 MiB with 3 processes, 361 with 4, 665 with 8, 810 with 10, 965 with 12. Longer runs were not measured |

## Measured

The whole pipeline, the commit before this change and this change, by turns on one quiet
machine (2026-12-26, AMD Ryzen 7 9700X, 16 threads, WSL2, Postgres 16; 1-minute load 2 to
7). 100 healthy organizations ask for 67 checks a second. How, and every scenario:
[LOADTEST.md](../../LOADTEST.md#fairness-between-organizations).

### The number

First with a prototype of the rule above (it looked 60 s ahead, which changes nothing where
the others' monitors run every 30 s), then with this code; both 2026-12-27, same machine.
How late the others' checks started, p95; every run of these cases is here. "This code" is
commit 93fbeffc, before it was rebased on v0.3.0, and was not measured again since: the
share, the claim and the slots are the same. In a check's path v0.3.0 added a second request
after the worker itself stood still ([ADR 0010](0010-check-deadline.md)) and took log lines away.

| Case | Processes | 5, at most half | 2, and all of them alone: prototype | This code |
| --- | --- | --- | --- | --- |
| One organization hangs, 67 checks/s for the others | 8 | **11.8 s** | 5.5 s | |
| Three hang, 65 checks/s for the others | 12 | **32.7 and 34.4 s** | 5.2 and 5.3 s | 5.3 and 5.4 s |
| The same with timeouts of 30 s | 12 | **90.7 s** | 5.3 and 5.1 s | 5.2 and 5.2 s |
| One hangs, 25 checks/s for the others: the default install | 4 | the same rule there: **15.1** and 6.0 s | 5.9 and 5.9 s | 6.7, 6.0, 6.3 and 6.2 s |
| The same | 8 | | 4.8 s | |
| One organization alone, 20 of its 200 monitors hang: its other 180 | 10 | **33.5 s** | 5.7 s | 4.4 and 4.0 s |
| Every target flaps, and 200 monitors of one go down at once: the storm | 8 | 4.7 s | | 4.9 and 4.7 s |
| One hangs, and all monitors are due in the same second | 8 | **25.9 s** | **21.0 s** | |
| Nobody hangs, `worker` is killed and started again 60 s later | 8 | **65.8 s** | **65.4 s** | **65.5 and 65.8 s** |

**Bold** misses the target of 10 s. On main the last case gives 31.5, 31.3 and 31.4 s: see
_A killed worker_. In the storm the others were told of an incident 2.0 s after it opened at
p95 (target 15 s).

- **The default install missed the target once in eight runs of the same rule** (15.1 s,
  23.6 s at most, 88% of the checks served). The cause is not known, so it can happen
  again: 4 processes at 25 checks a second have little in reserve.
- **When everything is due at once**, no share helps: 2,000 checks are 19 s of work for 8
  processes.

### A killed worker

65 s against main's 31 s is mostly a difference in what is counted. Here a monitor stays due
until its check starts, so the 60 s without a worker are in the figure. Main moves the due time
when it queues, so its figure starts again at every interval that passed with nothing
checked. What both can be compared by, two runs each:

| | main | This code |
| --- | --- | --- |
| Time between a monitor's last check before the kill and its first after it, p50 | 86 and 85 s | 89 and 90 s |
| The same, p95 | 107 and 107 s | 95 and 95 s |
| After the restart, the last check that started over 10 s late | 101 and 101 s | 20 and 20 s |

- **What an operator sees**: `scheduler`'s log says of every organization that its checks wait
  behind its own, `held_back` counts them, and once checks have waited 120 s
  `/ready/pipeline` fails with `checking`. After the restart all of it ends by itself.
- **The cost of the design**: a killed process or worker loses the checks it had started or
  fetched, and their slots stay taken: a started check's for 90 s from its start, one still
  waiting for a process for 90 s from its claim. An organization
  that loses all its slots at once gets no check until the next tick after that, 95 s after
  the kill, even if `worker` is back at once. In one of four runs (two of them with the variant
  below) that was 7 of 100 organizations, up to 137 s without a check; the prototype's run
  shows the same wait. On main a lost check waits for its monitor's next interval: 30 s here,
  up to a day for a daily one.
- **Fetching 1 message ahead for each process instead of 4 doesn't help**: 65.2 and 66.1 s, and
  the run with the 7 organizations is one of these.
- **Not shortened.** A slot must outlive the longest check, which Celery kills after 75 s: 80 s
  instead of 90 would win 10 s and leave 5 s of margin. To free the slots of a dead worker at
  once, each slot must name its worker and each worker must prove that it lives: a second
  mechanism that, when wrong, checks a monitor twice and lets an organization exceed its
  share. It would win at most those 95 s, for the few organizations hit.

### The cap itself

Before the number changed: one organization with 50 hanging monitors; how late the others'
checks started, the target being 10 s at p95 and 30 s at most:

| Processes | Before | 5, at most half | Always 5 | Always 3 |
| --- | --- | --- | --- | --- |
| 4 | p95 37.1 s, max 39.8 | cap 2: 56.8 s, 61.1 | 75.0 s, 78.6 | 67.1 s, 74.9 |
| 8 | 36.5 and 36.9 s, max 40.0 | cap 4: 9.5 and 8.2 s, max 14.2 | 14.7 and 16.9 s, max 25.2 | 5.6 and 5.6 s, max 7.7 |
| 10 | 36.1 s, max 39.8 | cap 5: 5.9 and 5.6 s, max 8.5 | 5.6 and 5.7 s, max 8.3 | |
| 12 | 36.4 s, max 40.0 | | 4.8 s, max 7.0 | |

5, at most half, meets the target on 8 processes with little margin.

- **More processes alone change nothing**: without a cap, the hanging organization takes
  them all, 12 of 12.
- **4 processes are too few for this load**, with nobody hanging too: it takes 5. There the
  others got 34 checks a second with a cap of 2 and 24 with 5, but 50 before this
  change, which dropped late checks, the hanging organization's among them. So on a host
  that is already overloaded, one organization hanging costs the others more than before:
  their checks are late and miss intervals. An operator sees it in the worker's queue, which is
  then never empty for 2 minutes (_simulated_; the command and the sizing rule:
  [OPERATIONS.md](../OPERATIONS.md#how-many-worker-processes)).
- **How many processes**: 3 of them, always busy, made 13 checks a second each. So
  _processes = checks per second / 13 + the cap, once for each organization that may hang
  at the same time_. For 67 a second that is 10 with a cap of 5 and 8 with one of 3, as
  measured. 13 holds for targets that answer in 50 ms.
- **A check costs a tenth more of a process**: 3 busy processes made 40.0 and 39.9 checks a
  second, against 44.1 and 44.2 before. Commits that don't wait for the disk
  (`synchronous_commit = off`) gave 39.5 twice, against 39.4 and
  39.2 at that commit, so they are not used.
- **A check starts in one statement**: it locks its row, reads the clock once the wait is
  over, then writes. As a transaction of five it took 2.1 ms, against 0.7 (1,000 starts,
  three times each, in memory).
- **The simulation** (first in, first out; 76 ms a healthy check) gives the share of
  checks served within 3 points of these runs for the claims with a cap. Its figures for
  5, at most half, were made before the runs: 10.6 s on 8 processes, and half of the
  checks served on 4. For the claim before,
  it gives the same p95 but too many checks served (79% on 8 processes, where 65
  and 72% were measured; 94% on 10, against 62%): it flatters the old claim. Its figures
  stand only where this ADR says _simulated_.

## Two releases at once

A release migrates first, so both releases meet on the new columns (ADR 0041).

- **The previous worker runs a message of the new claim:** it checks the monitor but
  neither moves `next_check_at` nor frees the slot. The slot counts for its 90 s, and then
  the same monitor, still due longest, comes first again. So while only the previous
  worker runs, an organization gets its share of checks every 90 s, 2 with the default, of
  the same monitors, and **its others are not checked at all**. `make up` replaces both
  within the same minutes; don't leave the new scheduler beside the previous worker.
- **The new worker runs a message of the previous claim:** the check runs at its time.
  Its lateness is not known, and no slot is passed on.
- **After a rollback** the previous claim ignores the slots: a monitor that was queued
  and not started is checked twice, once.
- **The previous scheduler beside the new worker** writes no note of who is alone: the cap
  holds. After a rollback the note ends within 15 s, and nothing reads it.

## Consequences

- `/ready/pipeline`'s `scheduler` no longer fails for monitors that wait behind their own
  organization's checks: with every slot in use, the scheduler is not what is late. It
  does fail when they wait and no tick has ended for 60 s. Each check that ends claims the
  next, so the slots stay in use without a scheduler, and only a tick gives an
  organization that is alone more than the cap. A tick that finds the queue full, or fails
  in one organization, still counts as one (`pipeline:checks:ticked`).
- The time since a monitor's last result says little about Pulse: it grows for an
  organization that holds itself up. How late the checks of everyone start is
  `check_lateness`.
- A healthy check that ended after its monitor's next one was due still leaves a line in
  `worker`'s log ([ADR 0017](0017-json-logs-and-request-ids.md)). Its due time decides
  that now, not its message's end, which is 10 minutes whatever the interval.
- Two claims per check instead of one share of a tick: the claim at its end locks and
  writes one more time.
- Each claim that finds a due monitor reads one key in Redis (0.3 ms). An idle
  organization costs the tick one statement, as before.

Known limits:

- **More organizations hanging at once than the sum allows still fill the worker.** On the
  default 4 processes that is two. The others are then late and miss intervals, but no
  monitor is left out for good: the queue is first in, first out, and each organization
  has at most its cap in it. Simulated, 2 of them on 4 processes and 5 checks a second:
  p95 43 s and 63% served.
- **A killed `worker` can leave an organization unchecked for 95 s**, however soon it is back:
  _A killed worker_.
- **One process protects nobody**: the cap is then 1 of 1.
- **The cap follows the setting, not the running processes.**
  - Fewer processes than `PULSE_WORKER_CONCURRENCY` weaken the protection, down to none.
    Such a worker logs one error as it starts, with both numbers and what to set, and
    works on: unfair checks are better than none.
  - More processes, or several `worker` containers, are safe, but the setting counts one
    container's: an organization that is alone gets that many, and the others stay idle.
    One container with a higher `PULSE_WORKER_CONCURRENCY`, up to 50, uses them all.
  - One case is not noticed: a `worker` given its own, lower value in its container while
    `scheduler` reads a higher one. The value belongs in `.env`, which all of them read.
- "Check now" runs in the request, outside the cap; the requests' own rate limit bounds it.
- The tick visits every organization in turn, so its queries grow with their number
  (ADR 0026); within an organization their count is fixed.
- A check started late is not made up for: the monitor's next one comes at its next
  interval. With too few processes for the checks, intervals are missed with nobody
  hanging too.
- A check whose slot could not be freed at its end (another claim held the lock for more
  than 1 s) is made once more when the slot runs out.
- A monitor whose check kills its process every time does so every 95 s, not once an
  interval, in its own organization's slots.

## When to revisit

- In production, checks of an organization whose own targets answer start more than 10 s
  late at p95: more processes, by the rule under _Measured_.
- Several organizations hang at the same time more often than now and then: a cap below
  half of the processes.
- More than 1,000 organizations: the tick itself (ADR 0026).
- An organization with several thousand monitors: the index on the held slots.
- `held_back` often names organizations whose targets are slow but answer: _The price_ is
  being paid. First a higher setting, with the processes the sum asks for. If the monitors
  are too many for that, a second queue for slow checks.
- Workers on several hosts: count the processes that run instead of reading a setting.
- `worker` is killed often (`docker compose ps` shows restarts, or its memory limit is
  reached), and organizations miss checks for 95 s each time: slots that name their worker.
- An organization is billed for, or promised, a number of checks at once: a limit of its
  own behind `limits_of()`, below this cap and never instead of it.
