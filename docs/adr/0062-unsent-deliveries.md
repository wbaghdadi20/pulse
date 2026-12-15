# 62. Unsent deliveries are sent

- Status: accepted, built in parts:
  - part 1, work after a commit never fails what was committed: this release;
  - part 2, the sweep that queues again every delivery whose queue message was lost:
    the next pull request.

  The ticket's choices (a sweep of old rows rather than late acknowledgement, every
  60 seconds on the `deliveries` queue, 2 minutes overdue, at most 1000 rows per
  organization and run, `failed` and `expired` kept apart, an outage ending nothing
  by itself, after-commit work made robust) were approved on 2026-12-10. The
  engineering choices below are this ADR's.
- Builds on: [ADR 0006](0006-alert-delivery.md) (the row first, the message after
  the commit), [ADR 0021](0021-early-ack-and-grace-period.md) (messages are acknowledged
  early), [ADR 0026](0026-schema-per-tenant.md) (work after a commit runs in the
  schema it was registered in), [ADR 0054](0054-delivery-per-destination.md) (deliveries, the claim).

## Part 1: work after a commit

### Context

Pulse writes a row and does the work that follows it once the transaction commits:
queue a delivery, drop the status page's cached copy, queue a mail
(`orgs.tenancy.on_commit`, ADR 0026). Django runs those callbacks one after the
other once the commit has happened and, by default, lets an exception from one of
them out to whoever committed. With Redis down, `cache.delete_many` raises: the
incident is committed, the request answers 500, and the callbacks registered after
the one that raised never run. A request that committed answers as if it had not,
and a client that retries a "check now" or a password reset does it twice.

### Decision

**D5. A callback that raises is logged and swallowed.** `orgs.tenancy.on_commit`
runs each callback inside its own `try`, the schema switch included, and logs one
ERROR line, `after_commit_failed: <module>.<qualified name> <exception type>`, with
the traceback and the organization's log fields (the organization the work was
registered for). It also registers the callback with Django's `robust=True`, which
catches what Pulse's own `try` cannot reach. The committer carries on and the
callbacks after it run, each in its own schema.

| Option | Gives | Costs |
|---|---|---|
| `robust=True` alone | one keyword | Django's own line (`Error calling <name> in on_commit() (<message>)`) puts the exception's text in the message, without the organization's fields |
| **Pulse's `try` and `robust=True`** (chosen) | one Pulse line naming the organization and the callback; Django's keyword is the safety net | two layers, the second used only for what the first cannot catch |
| Each caller wraps its own callback | precise ids in each line | every future callback must remember; the one place that registers them is the place to do it |

What the line carries: every callback registered today queues a task, drops a
cache entry or logs a line. None holds a customer's URL, an address or a secret.
The exception's text (in the traceback) is a library's, for example
`Error 111 connecting to redis:6379`.

What a swallowed failure leaves:

- a delivery's message not queued: the row stays `pending`, and the sweep of
  part 2 queues it; until then it waits (ADR 0054, "Known limits");
- the status page's cached copy not dropped: the page shows the previous state
  until the entry expires (`PULSE_STATUS_CACHE_SECONDS`);
- a mail not queued (an invitation, a password notice): not sent. The invitation
  stays `queued` until someone resends it (ADR 0050, "Known limits"); the password was changed and every
  session ended, only the notice is missing.

**D6. Tests fail when work after a commit fails, unless they say they expect it.**
With D5, a callback that raises in a test (`django_capture_on_commit_callbacks`
with `execute=True`, or a real commit) is logged and the test would still pass. An
autouse fixture (`tests/after_commit_guard.py`, loaded by `tests/conftest.py`)
watches the `orgs.tenancy` logger and fails the test at teardown when an
`after_commit_failed` line was logged, unless the test is marked
`after_commit_may_fail` (registered in `pyproject.toml`).

| Option | Gives | Costs |
|---|---|---|
| Nothing | no code | a broken callback goes unseen by the suite |
| **A guard fixture and a marker** (chosen) | the suite fails as it did before D5; a test that means it says so | one fixture, one marker |
| A setting that raises in tests | the old behaviour in tests | tests run different code from production |

### Consequences

- A request, task or command that committed answers what it would have, whatever
  fails after the commit. The failure is in the logs, at ERROR, with the
  organization.
- Ticket 42 (answering without Redis) still owns what happens before the commit:
  with Redis stopped, a person's request fails at the rate limiter
  (`core.ratelimit.fixed_window`) before any work starts.

### When to revisit

- `after_commit_failed` lines outside known Redis or broker outages: a callback is
  broken, find it.
- A callback that must not be lost (a payment, a contractual notice): it needs a
  row of its own and a sweep, as deliveries have, not an after-commit call.
