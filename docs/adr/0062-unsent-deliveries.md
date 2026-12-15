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
ERROR line, `after_commit_failed: <name> <exception type>`, with the traceback and
the organization's log fields (the organization the work was registered for). The
name is the callable's module and qualified name, its type's for a callable without
one (a `functools.partial`: never its repr, which shows its arguments), or the task's
for `delay_on_commit` and `apply_async_on_commit`
(`notifications.tasks.send_delivery.delay`). It also registers the callback with Django's `robust=True`, which
catches what Pulse's own `try` cannot reach. The committer carries on and the
callbacks after it run, each in its own schema.

| Option | Gives | Costs |
|---|---|---|
| `robust=True` alone | one keyword | Django's own line (`Error calling <name> in on_commit() (<message>)`) puts the exception's text in the message, without the organization's fields |
| **Pulse's `try` and `robust=True`** (chosen) | one Pulse line naming the organization and the callback; Django's keyword is the safety net | two layers, the second used only for what the first cannot catch |
| Each caller wraps its own callback | precise ids in each line | every future callback must remember; the one place that registers them is the place to do it |

What the line carries: every callback registered today queues a task, drops a
cache entry or logs a line, with ids and cache keys. None holds a customer's URL,
an address or a secret. The exception's message and traceback are in the line too:
today a library's connection error, for example `Error 111 connecting to
redis:6379`, which names a host and port, never a password. A callback whose
exception could carry a value (a URL with a token, an address) catches it itself and
logs its type only, as sending a delivery does.

What a swallowed failure leaves:

- a delivery's message not queued: the row stays `pending`, and the sweep of
  part 2 queues it; until then it waits (ADR 0054, "Known limits");
- the status page's cached copy not dropped: the page shows the previous state
  until the entry expires (`PULSE_STATUS_CACHE_SECONDS`);
- a mail not queued (an invitation, a password or second-factor notice): not sent. The invitation
  stays `queued` until someone resends it (ADR 0050, "Known limits"); the password or the second factor
  changed (and, where the change ends them, every session ended), only the notice is missing.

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

**Account notices are best effort.** The mails that tell a person of a change to
their account (the password changed, a second factor set up, removed, reset or a
recovery code used, an invitation) are queued after the commit. When
that queueing fails, the change stands and the mail is not sent: Pulse's ERROR line
is the only record, and no sweep finds it. Before, the request answered 500 and the
mail was lost just the same. A row per notice and a sweep, as deliveries have, would
make them as reliable as alerts, at the cost of a table and a job; the change itself
is in the account's activity (`/me/activity`) whether or not its notice was mailed.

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
- An operator finds an `after_commit_failed` line for an account notice, or a
  customer asks why a password or second-factor change or an invitation was never mailed: a row per
  notice and a sweep.
- A callback that must not be lost (a payment, a contractual notice): it needs a
  row of its own and a sweep, as deliveries have, not an after-commit call.
