---
name: pulse-celery
description: How Pulse writes background work - a task that runs in the schema it was queued from, ids not objects, queueing after commit, at-least-once effects made idempotent, retries with backoff, hard time limits and the grace period they need, beat entries run per organization, and Redis keys, locks and caches that carry the schema. Use when adding or changing a Celery task, a beat entry, a retry, a cache entry, a Redis lock or key ("add a task", "periodic job", "queue after commit", "retry", "Redis lock", "cache key"). Not for row locks, select_for_update or deadlocks (pulse-data), the schema model itself (pulse-tenancy) or test fixtures (pulse-testing).
metadata:
  sources: [config/celery.py, orgs/worker.py, monitors/tasks.py, monitors/locks.py, monitors/claims.py, monitors/shares.py, monitors/alerting.py, monitors/clients.py, compose.yaml, tests/test_project_files.py, tests/orgs/test_task_schemas.py, docs/adr/0005-scheduling.md, docs/adr/0058-readiness-and-pipeline-health.md, docs/adr/0006-alert-delivery.md, docs/adr/0008-one-check-per-interval.md, docs/adr/0069-fairness-between-organizations.md, docs/adr/0021-early-ack-and-grace-period.md, apikeys/tasks.py, core/tasks.py, core/mail.py]
---

# Tasks and Redis in Pulse

Every `@shared_task` is an `orgs.worker.OrganizationTask` (`config/celery.py`): the message carries the schema of the
connection that sent it, and the worker runs the task there, or raises `NoSuchOrganization` when no organization owns
that schema. Called directly (in a test or a service), a task runs in place. No result backend. A task of a deleted
organization stops where it starts, by any of the three paths, with one INFO line `task_not_run_organization_deleted`
and no retry (ADR 0061); one whose schema the purge drops while it runs stops at its next statement with a WARNING
`task_stopped_organization_gone`, no retry (ADR 0059 Part 4); loops over organizations (`in_each_organization`) leave deleted ones out.

## Add a task

1. **Thin, by id.** A `@shared_task` in the app's `tasks.py` loads the row by id (`select_related` what the service
   reads); a row gone is "nothing to do", logged at INFO; it calls the same service the API uses and logs one line
   with ids, never URLs, names or secrets. Arguments are ids: they sit in Redis in clear.
2. **Queue after the commit, from the organization's schema**: `task.delay_on_commit(pk)` or
   `tenancy.on_commit(lambda: task.apply_async(args=(pk,)))`. Never tenant work from public; never a schema name as an
   argument (the header carries it). A callback that raises is logged (`after_commit_failed`) and swallowed, and the
   next one runs (ADR 0062): what must not be lost needs a row and a sweep, as deliveries have.
3. **A repeat must be harmless.** Tasks are acknowledged early (ADR 0021: a killed worker's task is lost, not
   redelivered) and a message can still arrive twice. Use a unique constraint (`uq_alert_incident_kind`), a claim
   under a lease (`send_delivery`, ADR 0054), `ON CONFLICT DO UPDATE` (the roll-up) or a Redis lock (`run_check`).
4. **A hard `time_limit`** sized to the work. A limit above `CHECK_TIME_LIMIT_S` raises the worker's
   `stop_grace_period` in `compose.yaml` in the same PR, with `tests/test_project_files.py` comparing the two. No soft
   limit on a task that uses `in_each_organization`: it would catch the exception. `notifications.tasks` run in the
   `deliveries` container instead (the queue `deliveries`, `CELERY_TASK_ROUTES`): its `stop_grace_period` is compared
   with `notifications.deliveries.attempt_time_limit_s` at its largest (a mail's). The one exception: `orgs.tasks.purge_deleted`
   (an hour) keeps the worker's grace, because a stop that kills it rolls back the object in progress and the next
   night carries on (ADR 0059).
5. **`expires`** when a later message replaces this one (beat's tick 5 s), or when it would be useless by then
   (`run_check`, 10 minutes: its monitor stays due and is queued again).
6. **Retries** only when the receiver fails; a monitored site being down is never a task failure. Something to tell
   an organization's destinations is a notification (`notifications.services.notify` in the producer's
   transaction, as `monitors.alerting.queue_alert` does), never a task of its own: the delivery machine claims each
   attempt under a lease in Postgres, reads the row once more right before the request (`still_holds`), and
   queues a new message for the next one (`notifications/deliveries.py`,
   ADR 0054). Mail to a person is a task that retries itself: copy `accounts.tasks` (`bind=True`, `max_retries`,
   `raise self.retry(countdown=wait)`). A retry keeps the headers, so it stays in its organization. No retry on a
   domain error or a missing row.
7. **A setting it reads** gets a bound in `core/system_checks.py`; worker and beat refuse to start on a bad value, and
   on a tenant app's table in `public` (`core.startup.check_database_at_start`, `pulse.E042`).
8. **Tests**, the one list of what a task needs (how to write each: `pulse-testing` recipes, "A task"): its name in
   the list in `tests/orgs/test_task_schemas.py::test_every_task_is_checked` (every `monitors.`, `apikeys.`,
   `notifications.` and `orgs.` task; a new app's tasks add its prefix there and import its `tasks` module, as `apikeys.tasks` is); where and from which
   schema it is queued; a run as the worker in globex that changes only globex.
9. **Messages cross releases** (ADR 0041): during a release the new worker runs what the old beat queued, and after a
   rollback the old worker runs the new ones. A task's name and arguments stay accepted for one release: a new
   argument is optional, a renamed or removed task stays as a stub that does the same for one release. Review only.

## Add a periodic job

1. A task as above. Per organization: it runs in public and calls `in_each_organization("<name>", work)`; `work` runs
   inside each schema; one organization failing is logged, the rest still run, and the task fails at the end naming
   them. Public-only work (`accounts/tasks.py`) is a plain task.
2. A lock timeout if it takes locks others hold (`pulse-data`), a hard time limit, `expires` if a later run replaces
   it.
3. The entry in `CELERY_BEAT_SCHEDULE` (`config/settings.py`, UTC), with a comment saying why that time.
4. Tests marked `starts_in_public`, with two organizations: one failing does not stop the other.
5. README "Scheduled checks and alerts" or docs/OPERATIONS.md "Data retention" says what it does and how to run it by hand.

Queues (`CELERY_TASK_ROUTES`): the tick, `monitors.tasks.enqueue_due_checks`, goes to `scheduler`, taken only by the
`scheduler` container (one process; ADR 0058); `notifications.tasks.*` to `deliveries` (ADR 0054), the sweep
`sweep_deliveries` included (every 60 s, `expires` 60 s: it runs only while that queue is short, ADR 0062); every other task
to the default queue, which `worker` takes. A
message's queue follows its own task's route, never the queue of the task that sent it. A task on a new queue needs
the container that consumes it, in every list that names Pulse's services (`tests/test_project_files.py`, the
Makefile, docs/DEPLOY.md, CI's `compose` job), or its messages wait in Redis with nothing taking them.

The daily ones, in UTC: `accounts.tasks.delete_ended_sessions` (03:00), `delete_old_account_events` (03:05) and
`delete_old_recovery_proofs` (03:10) in public, then `apikeys.tasks.delete_ended_keys` (03:15) in each organization,
then `core.tasks.delete_old_outgoing_mail` (03:20) and
`accounts.tasks.delete_expired_password_resets` (03:25) in public, then `orgs.tasks.purge_deleted` (03:30), which
enters each organization itself (ADR 0059).

A task that sends mail calls `core.mail.send` outside any transaction of its own (the reservation is `durable`), from
the organization's schema with that organization, and treats `MailRateLimited` (wait `retry_after`) and
`MailUnavailable` or a temporary `MailRefused` as reasons to retry; a permanent `MailRefused` is final.
`core.mail.retry_delay(attempt, schedule, retry_after)` gives the wait (a fixed schedule with a tenth of jitter, at
least the limit's `retry_after`, `None` once spent); `accounts.mailing.attempt` (account mail: resets and notices) is the shape to copy, and
`orgs.invite_mail.attempt` for an organization's mail (locks, then a round number on the row so a stale task writes
nothing; its outcome written `WHERE` the round is unchanged). `core.mail.MAIL_SOFT_TIME_LIMIT_S` and
`MAIL_TIME_LIMIT_S` are the time limits of a task that sends one message. A token a
mail carries is made in the attempt, never passed in the message (ADR 0050); the commit that stores its hash also takes
the message's turn (an invite's round moves on; a reset's link is newer than the message's `since`, and a failed one keeps its row, expired), and the retry
carries the new one, so a copy of the message makes no second token and the mailed link keeps working. Those two
limits are the only bound on a whole attempt: smtplib's timeout is per read, and a relay can trickle reply lines
without end (ADR 0045, D8). `SoftTimeLimitExceeded` is a reason to retry, as in `accounts.mailing.attempt`.

## Checks

`monitors/claims.py` (ADR 0069): an organization has `shares.allowed()` slots (`monitors/shares.py`: the setting's cap, or
every process when the tick noted it is alone). The claim holds one per
monitor (`check_held_until`), `run_check` starts only while its monitor is due and held, and the end of a check frees
the slot and claims the next due monitor. The header `lent_until` marks a slot
beyond the share: `run_check` asks `shares.lending()` before it starts and otherwise gives the slot back. The header `holds_a_slot` tells a message of this claim from one the previous
release queued. Anything else that runs checks from a queue takes a slot the same way. A slot that ran out was never
freed, so its monitor is due again whatever `next_check_at` says; a check that raised `OperationalError` or
`InterfaceError` is made again at the same time, its slot passed on. The next message is queued after the monitor's Redis
lock is released: it may be for the same monitor.

Statements of Celery's processes end after 10 s (`config/celery.py`, `STATEMENT_TIMEOUT_S`). A task whose statements
need longer wraps them in `core.db.statements_timed_out` with its own bound, as the roll-up and the purge do; a delete
of rows without a bound uses `core.db.delete_in_parts`. A timeout can stop a task between any two statements: what must
agree goes in one transaction (a result and its incident decision, `services.check_monitor`), and a task that sends mail
wraps its work in `core.mail.again_if_stuck`.

## Redis

- One server: Celery's queue in db 0 (`CELERY_BROKER_URL`); caches, locks and rate limits in db 1
  (`PULSE_REDIS_URL`); tests in db 15 (`redis_db`). Emptying the cache must never drop queued tasks.
- The `default` cache prefixes keys with the current schema: write and invalidate an entry from the same schema (the
  status page is invalidated with `tenancy.on_commit`, inside the organization, and stored with `cache.add` so a
  deleted organization's marker is never replaced, ADR 0061). The `ratelimit` cache is not
  prefixed, on purpose: one count per client across organizations (ADR 0016).
- Keys built for `monitors.clients.redis_client()`, only for what the cache API cannot do (locks, scripts), carry the
  schema by hand: `lock:{current_schema()}:monitor:{id}` (`monitors/tasks.py` `lock_key`). The exception is the
  installation's own: `pipeline:checks:waiting` and `pipeline:checks:finished` (`monitors/progress.py`), schema-free on
  purpose, kept a day (`KEPT_S`), written by Lua scripts that read Redis's `TIME`, through `bounded_redis_client()`
(timeouts: its writer may be the worker's main process). The tick sets the first before it publishes; the
  `task_postrun` and `task_failure` receivers for `run_check` (`monitors/tasks.py` `a_check_ended`) set the second and
  delete the first. `/ready/pipeline`'s `checking` reads them (ADR 0058). Schema-free too: `pipeline:checks:ticked`,
  when a tick last ended (`scheduler` reads it), and `pipeline:checks:alone` and
  `pipeline:checks:held_back`, which the tick writes for 15 s (`monitors/shares.py`, ADR 0069).
- A task that runs for every monitor writes nothing when all is well: its name in `core.logs.SPEAK_FOR_THEMSELVES`
  drops Celery's `received` and `succeeded`, so the task logs, with the object's id, whatever is not routine, and a
  `task_failure` receiver names it when it is killed (`run_check`, ADR 0017).
- Locks (ADR 0008): `monitors.locks.acquire(key, ttl_s)` and `release(key, token)`, which deletes only its own token.
  The TTL outlives the task's hard limit. Locks are for one-at-a-time across processes; rules between rows belong to
  the database.
- Clients are one per process (`@cache` factories in `monitors/clients.py` and `core/outbound.py`), never one per task; tests monkeypatch the
  factory. Default tests use LocMem caches, so a key that forgets the schema is caught only by a `redis_db` test or
  review.

## Known gaps

ARCHITECTURE.md "Known limits": a lost `send_delivery` message, or a task that died after its claim, is queued
again by `notifications.tasks.sweep_deliveries` (every minute, ADR 0062) about 3 minutes late, and not while the
`deliveries` queue is more than a minute deep; a crash after the claim, or during the check, delays it until its slot ends (90 s). From the code: "check now" (`services.check_monitor_now`) runs in
the request without the Redis lock, so it can overlap a scheduled check of the same monitor; it records nothing.
