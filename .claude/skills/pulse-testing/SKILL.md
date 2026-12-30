---
name: pulse-testing
description: How Pulse is tested - running the suite in the dev stack or on the host from a second checkout (a worktree) against your own Postgres and Redis, the kept test database with acme, globex and the template, the autouse fixtures and helpers, recipes for an endpoint, roles, a query count, a race on two connections, a migration, a task, SSRF, a setting, logs and properties, and what a failure usually means. Use when writing or reviewing tests, choosing which tests to run, running them from a worktree, or reading a failure ("run the tests", "which fixture", "test a race", "passes alone, fails in parallel"). Not for which tests a new route or task must add (pulse-django for routes, pulse-celery for tasks).
metadata:
  sources: [pyproject.toml, Makefile, compose.yaml, .github/workflows/ci.yml, tests/conftest.py, tests/orgs/conftest.py, tests/core/conftest.py]
---

# Testing in Pulse

Tests live in `tests/<app>/`; shared fixtures in `tests/conftest.py`.

## Where to run them

- **In the checkout the dev stack runs from**: `make test`, one file with `make test ARGS=tests/monitors/test_retention.py`.
- **In any other checkout** (a git worktree, a second clone): never `make` or `docker compose exec`; run `pytest` on
  the host against a Postgres and Redis of your own: `references/running.md`.

## What every test relies on

- The test database is kept (`--reuse-db`) with `public`, the template, and two committed organizations, `acme` and
  `globex`, each `ready` at the code's release in `public.schema_releases`. Each xdist worker has its own. After a migration change, run once with `--create-db`.
- Every test that uses the database runs inside acme (autouse `in_tenant`) unless marked
  `@pytest.mark.starts_in_public` (as a worker or `manage.py` would). `with globex:` runs a block in the other one.
- No real network: the autouse `dns` fixture answers every lookup (`dns["host"] = ["10.0.0.1"]`; `[]` does not
  resolve; other names get a public address); probes go through `fake_check` or `httpx.MockTransport`.
- Caches are LocMem (autouse `local_cache`); real Redis only through `redis_db` (db 15, a file lock across workers).
- Redis that refuses, hangs or comes back: `redis_valve` (both caches and `redis_client` on a real Redis behind a port;
  `refuse()`, `hang()`, `drop()`, `slow(s)`, `refuse_writes()`, `paused(s)`, `open()`), with `guard_clock(s)` to
  let the breaker's 5 s pass (ADR 0067). `redis_fails()`: gone, then refusing writes, for a limit that must answer 503.
- Mail is off (autouse `mail_off`, whatever `.env` says): a test that sends sets `PULSE_EMAIL_HOST` and
  `PULSE_EMAIL_FROM` (and `PULSE_PUBLIC_URL` when the mail holds a link; `mail_on` in `tests/orgs/conftest.py` sets all
  three), and reads `django.core.mail.outbox` (Django's in-memory backend replaces every mailer). An invite made with
  mail off hands over its token: `handed(new_invite)` (`tests/conftest.py`) returns it. The
  relay's side: the `relay` fixture of `tests/core/test_mail_smtp.py`, a scripted SMTP server on a local port.
  `outgoing_mail` is in public: a `committed` test that sends deletes its rows (`mail_rows` in
  `tests/core/test_mail_limits.py`).
- A second connection sees only committed rows: the `committed` fixture, never `transaction=True`.
- Work after a commit that raises is logged, not raised (ADR 0062), so the autouse `after_commit_guard`
  (`tests/after_commit_guard.py`) fails the test at teardown on an `after_commit_failed` line. A test that makes a
  callback fail on purpose is marked `@pytest.mark.after_commit_may_fail`.
- Sign-up without an invitation is closed, as in production (`PULSE_SIGNUP=closed`): a test that posts `/signup`
  with an organization, or calls `accounts.services.signup`, takes the `open_signup` fixture, per test or per module.
  Never for the whole suite: the default is what most tests run.
- Defaults (`user`, `api`, `monitor`) grant access in acme only (`assert_in_acme`): a test expecting a 404 elsewhere
  names its own member.
- Names are sentences about behaviour (`test_a_member_of_another_organization_gets_404`); a docstring only when the
  setup is not obvious.

## References

| File | Read when |
|---|---|
| `references/fixtures.md` | Choosing a fixture or helper |
| `references/recipes.md` | Writing a test for an endpoint, roles, a query count, a race, a migration, a task, SSRF, a setting, logs or a property |
| `references/running.md` | Running from a second checkout; the checks before a PR; reading a failure |
