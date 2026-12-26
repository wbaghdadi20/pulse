# Upgrading from v0.3.0

## Before upgrading: breaking changes and required actions

**Nothing beyond the usual steps: migrate first, then the new code
([DEPLOY.md → Running one](../DEPLOY.md#running-one)). With more than one organization, one with many monitors on slow
targets may be checked less often from now on ([Application and API](#application-and-api)).**

### Database and migration

- **No planned stop.** One migration adds two empty columns to each organization's `monitors`; it reads and rewrites no
  rows, and v0.3.0 works beside it.
- **Don't run the new `scheduler` beside v0.3.0's `worker` for longer than the upgrade takes.** `make up` replaces both.
  While only the old `worker` runs, each organization gets its share of checks every 90 s, of the same monitors, and its
  others are not checked. If `make up` stopped between the two, run it again.
- **After a rollback** nothing is left to do: v0.3.0 ignores the two columns and `PULSE_CHECKS_PER_ORGANIZATION`. A
  monitor whose check waited in the queue at that moment may be checked twice.

### Configuration

- **New and optional: `PULSE_CHECKS_PER_ORGANIZATION`, default `2`.** The checks one organization runs at once while
  others are active, at most half of `PULSE_WORKER_CONCURRENCY`
  ([CONFIGURATION.md](../CONFIGURATION.md)).
- **`PULSE_WORKER_CONCURRENCY` is now read by Pulse too, and has bounds: 1 to 50.** Any other value stops the services
  at start (`pulse.E047`), and `make deploy-check` shows it before. Set it in `.env` only: `scheduler` and `worker` must
  read the same value. A `worker` started with fewer processes than it says logs `This worker has fewer processes` and
  works on, with less protection. How many you need:
  [OPERATIONS.md → How many worker processes](../OPERATIONS.md#how-many-worker-processes).

### Application and API

The API is backward-compatible with v0.3.0: for the holder of the metrics token, `GET /ready/pipeline` has one more
field, `held_back`.

- **One organization's slow or hanging targets no longer hold up everyone's checks**
  ([ADR 0069](../adr/0069-fairness-between-organizations.md)). While others are active, an organization runs at most 2
  checks at once; its other monitors wait behind its own. One that is alone uses every process, as before.
- **The price is paid by a large organization with slow targets.** With 100 monitors every 30 s whose targets take 2 s
  to answer, each is checked about every 100 s while others are active. Its outages are found later, and its reports
  show the gaps as unknown time, never as an outage. After the upgrade, look for such organizations; on the host, in
  Pulse's checkout (it changes nothing):

  ```bash
  docker compose logs --since 1h scheduler | grep 'wait behind'
  ```

  No line: nobody is held back. What to do about one:
  [OPERATIONS.md → How many worker processes](../OPERATIONS.md#how-many-worker-processes).
- **A late check is made late, not dropped.** A check that waited longer than its monitor's interval was skipped before;
  now it runs when a process is free. On a host with too few processes everyone's checks are therefore later than
  before, not fewer for some.
- **A check cut off by a crash or a restart of `worker` or Postgres is made again within about 95 s**, not at the
  monitor's next interval, which for a daily monitor was a day later.

### Deployment

- **`scheduler` looks for due monitors every 5 s, not every 10**, so checks start sooner. It writes twice as many lines:
  the newest 100 MB hold about 4 days instead of 9
  ([OPERATIONS.md → How long logs are kept](../OPERATIONS.md#how-long-logs-are-kept)).
- **A database statement of `worker`, `deliveries` or `scheduler` is cancelled after 10 s**, except in the hourly
  roll-up and the purge. `canceling statement due to statement timeout` in their logs means that something held a lock
  that long; the work is tried again.

## Highlights

- One organization's hanging targets no longer make everyone else's checks and alerts late.

## Deprecated

None. Nothing in this release's API is deprecated, given a sunset or removed.
