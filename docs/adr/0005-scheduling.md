# 5. Celery with Redis, one beat tick that queues what is due

- Status: accepted, due-detection superseded in D7, amended 2026-11-20 (Tenancy, "Organizations and their schemas"), 2026-12-15 (the tick on its own queue, ADR 0058)
  and 2026-12-26 (a tick every 5 s, not 10: [ADR 0069](0069-fairness-between-organizations.md))
- Date: 2026-11-10 (D6)

## Context

Every monitor must be checked every `interval_s` seconds without anyone asking,
and monitors are created and deleted at runtime through the API.

## Options for running the work

1. **A loop or APScheduler inside the web process.** No new services. Every
   gunicorn worker would run its own scheduler, and a slow check would hold a
   request worker.
2. **Celery workers with Redis as the broker** (chosen). Named by the ticket,
   and Redis is needed in D7 anyway.
3. **Celery with RabbitMQ.** A purpose-built broker with durable queues. One
   more service to run for guarantees a check does not need: a lost check is
   replaced by the next one.

## Options for the schedule

1. **One beat entry per monitor.** Beat's schedule is static configuration;
   changing it at runtime needs `django-celery-beat` and its tables.
2. **One beat entry, a ten-second tick, and a query for what is due** (chosen).

## Decision

Beat queues `enqueue_due_checks` every 10 s. That task selects monitors whose
`last_checked_at` is null or older than `interval_s` and queues one
`run_check(monitor_id)` each. The schedule is data in `monitors`, so the API
changes it with no redeploy. Tasks take ids and load the row fresh.

> Replaced on 2026-11-11 by [ADR 0008](0008-one-check-per-interval.md): what is due is
> `next_check_at`, claimed in one transaction before anything is queued, so neither the
> 10 to 20 s nor the duplicate checks below remain.

> Replaced on 2026-12-26 by [ADR 0069](0069-fairness-between-organizations.md): the tick comes every 5 s, and
> queues as many of an organization's due monitors as its share allows, not all of them.

## Consequences

- Workers scale horizontally; beat must stay at one instance.
- Intervals are quantised to the tick: a 10 s monitor is checked every 10 to 20 s.
- `run_check` never retries. A down target is a result, and a retry would turn
  one failed check into several.
- "Due" depends on `last_checked_at`, which moves only when a check finishes. A
  check that outlasts its interval, or a backlog, is queued again. This is the
  duplicate-check bug D7 fixes.
- Celery's default acknowledges a task when a worker takes it, not when it
  finishes. A worker killed mid-task loses that task. Why that default is
  kept, and what late acknowledgement would change: ADR 0021.

## Amended 2026-11-20 (Tenancy, "Organizations and their schemas")

Monitors live in one schema per organization ([ADR 0026](0026-schema-per-tenant.md)).
Beat still queues one `enqueue_due_checks` every 10 s; the task enters each
organization's schema in turn and claims its due monitors there, and each
`run_check` message carries the schema it was queued from. A tick no worker has
started within 10 s of being queued expires, since the next one is already queued;
the task's hard time limit is 60 s.

When to revisit: only if [ADR 0026](0026-schema-per-tenant.md) is reopened; this amendment makes no choice of its own.

## Amended 2026-12-15 (Readiness and pipeline health)

The tick has a queue of its own, `scheduler`, consumed by a container of its own with
one process ([ADR 0058](0058-readiness-and-pipeline-health.md)). `worker` consumes the
default queue only: the checks, alerts, roll-ups and daily deletions. Beat is
unchanged and still the only clock. So a stopped `scheduler` stops the ticks while
queued checks still run, and a stopped `worker` stops the checks while the ticks still
claim: the two can be told apart.

When to revisit: as [ADR 0058](0058-readiness-and-pipeline-health.md) says; this amendment makes no choice of its own.
