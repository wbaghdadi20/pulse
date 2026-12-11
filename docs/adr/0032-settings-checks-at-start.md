# 32. The settings checks run when the API, the worker and beat start, through Django's system checks

- Status: accepted
- Date: 2026-11-25 (ticket "Settings checks run when the API and workers start")

## Context

Every bound on a setting is a Django system check in `core/system_checks.py`
(`pulse.E001` to `pulse.E014`): thresholds 1 to 10 and within the raw checks kept,
alert attempts, timeouts, lock timeouts, the JWT secret's length. Django runs system
checks before most management commands (`check`, `migrate_all`, `seed_demo`,
`createsuperuser`; not `shell`) and in `runserver`, never in a WSGI or Celery
process. In production none of those commands starts a process:

- `api` runs gunicorn (the image's `CMD`), which imports `config/wsgi.py`. Django's
  WSGI handler runs no checks.
- `worker` and `beat` run `celery -A config ... worker|beat`. Celery's Django fixup
  calls `run_checks()` as they start (`celery/fixups/django.py`, `validate_models`)
  but throws the result away.

So after editing `.env`, `docker compose up -d` recreated the three containers with
the bad value and ran no `migrate_all`, and a release that starts the image before
migrating did the same. Example: `PULSE_FAIL_THRESHOLD=10` and a daily monitor that
can never open an incident, with nothing said until the next `migrate_all`.

## Options

Where the API runs them:

| Option | Gives | Costs |
| --- | --- | --- |
| **`config/wsgi.py`, after the application is loaded** | any WSGI server; gunicorn's own path for a worker that fails to boot: the master stops instead of starting another worker | runs in each gunicorn worker process (2 by default), under 10 µs each; under `runserver` a second time, after its own checks |
| A hook in `gunicorn.conf.py` (`on_starting`, in the master) | once per gunicorn start, before the socket is opened | Django loaded in the master, which today never loads it (ADR 0017); gunicorn only |
| An `ENTRYPOINT` that runs `manage.py check --tag pulse_settings`, then the command | one place for all three containers | a second Django start (0.3 s measured) on every container start; a wrapper as PID 1 unless it `exec`s; skipped by `--entrypoint` and by anything run outside the image |

Where the worker and beat run them:

| Option | Gives | Costs |
| --- | --- | --- |
| **Celery's `import_modules` signal** | sent once by both the worker and beat, after the Django fixup's `django.setup()` and before either connects to the broker; the same hook Celery's own Django checks use | a less known signal than the two below |
| `worker_init` and `beat_init` | the documented "starting" signals | two receivers; `beat_init` comes after beat says it is starting; both only log a receiver's exception, so stopping there needs `SystemExit` |
| Use the result of the fixup's `run_checks()` | the checks already run there | a change inside Celery |

Somewhere else altogether:

| Option | Gives | Costs |
| --- | --- | --- |
| Bounds in `config/env.py`, as settings load | every process stops there, the gunicorn master included, as an unparseable value already does (`EnvError`) | `pulse.E014` needs `MAX_INTERVAL_S` from `monitors.models`, which cannot be imported while settings load; rules that compare two settings get awkward; the ids, hints, silencing and `manage.py check`'s report are lost; a second mechanism next to the system checks |
| `CoreConfig.ready()` | one place for every process | runs in every management command, the test session and `celery call`; `manage.py check` would crash during setup instead of printing its report |

Which checks:

| Option | Gives | Costs |
| --- | --- | --- |
| **Only those under the tag `pulse_settings`** | configuration only: no Postgres, no Redis, microseconds | Django's own checks (models, URLs, security) still run only with `manage.py check`, `migrate_all` and `runserver` |
| Every Django check | a broken URL conf caught too | about 6 ms per start, and a check of Django or a library that becomes an error in an upgrade stops production |

## Decision

**The API runs them in `config/wsgi.py`, the worker and beat on Celery's
`import_modules` signal (`config/celery.py`); both call `core.startup.check_settings_at_start`,
which runs only the checks tagged `pulse_settings`.**

- `core/system_checks.py` registers `check_bounded_settings` under the tag
  `pulse_settings`. `manage.py check` with no tag still runs it, and
  `manage.py check --tag pulse_settings` runs exactly what the processes run.
- `check_settings_at_start` calls Django's `run_checks(tags=["pulse_settings"])`.
  An error (silenced ones left out) raises `ImproperlyConfigured` with every error's
  line, in `manage.py check`'s format. A warning is logged at WARNING (a lesser
  message at its own level), also when an error then stops the start, and
  otherwise the start goes on. A start that passes logs one INFO line, `settings checked at start`.
- In the API the exception is left to gunicorn: it logs `Exception in worker process`,
  prints the message, and exits with 3 (`Reason: Worker failed to boot.`). When
  two workers fail at the same moment, gunicorn 26.2 raises that same stop again
  while stopping and exits with 1 and a traceback instead: 12 of 20 tries with 4
  workers (measured on 26.2; not repeated on 27, pinned since 2026-12-10). Either
  way it exits, with the message. A
  `SystemExit` there would be wrong: a worker that exits with any other code is
  replaced by a new one, which fails the same way, for ever (tried: 107 workers
  started in 6 s).
- In the worker and beat the receiver logs the message at CRITICAL, through the
  JSON logs Django has set up, and raises `SystemExit(1)`. An exception would be
  logged by the signal with its traceback and raised again by Celery with another.

## Consequences

- A setting out of its bounds can no longer reach a running process: `api` exits
  with 3 (or 1, above), `worker` and `beat` with 1, each with the check's message, before the API
  answers a request and before the worker or beat touches the broker. Compose sets
  no restart policy, so the container stays `Exited`; under an orchestrator that
  restarts it, the symptom is a restart loop with the message each time.
- Nothing runs per request or per task: the API runs the checks as a gunicorn
  worker loads the app, the worker and beat once as they start. On Linux a prefork
  child is forked after that and does not send the signal again; where children
  are spawned instead (macOS), each runs the checks once as it starts.
- A new bound in `check_bounded_settings` is enforced at every start without more
  work. A check registered without the tag runs only from `manage.py`.
- Celery's fixup still runs every check and ignores the result; left as it is.
- `celery call` and `celery inspect` are clients and do not run them; `celery
  shell` and `celery report` send the same signal and do, which is harmless.
- `config/asgi.py` does not run them: nothing serves Pulse over ASGI.
- Tested by starting the real command lines (the `Dockerfile`'s `CMD`, compose's
  worker and beat commands) in a subprocess, with nothing listening at the Postgres
  or Redis address (`tests/test_start_checks.py`), and by CI on the built image with
  no network ("Image refuses a bad setting").

## When to revisit

- **A settings check needs Postgres, Redis or the network** (a webhook URL that
  must resolve, a database setting compared with the server): under
  `pulse_settings` it would stop every process during a database blip. Register
  it under another tag, run by `migrate_all` only. Signal: a check that opens a
  connection.
- **The API is served differently**: gunicorn's `preload_app` turned on (the
  checks then run once, in the master, before the workers fork; still correct), or
  an ASGI server (`config/asgi.py` then needs the same call). Signal: a change to
  the `Dockerfile`'s `CMD` or to `gunicorn.conf.py`.
- **Celery changes the signal**: `import_modules` renamed, sent later, or sent from
  `celery call`. Signal: `tests/test_start_checks.py` failing after a Celery
  upgrade.
- **The checks get slow**: today under 10 µs a run. Signal: a run over 10 ms,
  which with many gunicorn workers would show in start-up time; then move the
  API's call to the gunicorn master (the `gunicorn.conf.py` hook above). To measure, in the
  running `api` container (the number printed is milliseconds a run;
  `logging.disable()` keeps the 1000 INFO lines from printing):

  ```bash
  docker compose exec api python manage.py shell -c "import logging, timeit; logging.disable(); from core.startup import check_settings_at_start; print(timeit.timeit(check_settings_at_start, number=1000))"
  ```

## Amended 2026-12-10: restart policies ([ADR 0042](0042-production-defaults-on-one-compose-host.md))

`api`, `worker` and `beat` now have `restart: unless-stopped`. A setting out of its bounds no longer leaves the
container `Exited`: Docker starts it again and it exits again, with the same message each time, until `.env` is
fixed. `up --wait` fails as soon as Compose sees the container unhealthy (measured: 8 s with
`PULSE_FAIL_THRESHOLD=8`). The checks themselves are unchanged.
