---
name: pulse-gotchas
description: The traps Pulse changes most often get wrong - migrations, tenancy, locks, roles, the order of answers, OpenAPI, tests, Celery, Redis and Python 3.14 typing - one line each with the rule, what catches it and where the how lives. Use first on every Pulse task, before planning, implementing or reviewing, and as the checklist a diff must pass ("what could go wrong", "what am I missing"). Not the how - each line points to the domain skill that holds it.
metadata:
  sources: [compose.yaml, pyproject.toml, .pre-commit-config.yaml, core/db.py, core/mail.py, core/system_checks.py, orgs/tenancy.py, orgs/policy.py, orgs/models.py, orgs/template.py, core/ssrf.py, core/outbound.py, tests/conftest.py, tests/orgs/test_every_route.py, docs/adr/0003-database-enforced-rules.md, docs/adr/0026-schema-per-tenant.md, docs/adr/0034-teams.md, docs/adr/0036-visibility-inside-an-organization.md]
  verified-at: 75bea3a1ea62c836a21de99508e08a4f98b18a85
---

# Pulse gotchas

One line per trap. "Review" means nothing automatic catches it. The last column names the source and the skill that
holds the how. The traps of every task are here; read a file below only when your change touches its area.

| Your change touches | Read |
|---|---|
| A view, serializer, route, role action, API key or error | `references/api.md` |
| A model, migration, query, lock, schema switch or raw SQL; times stored or compared; tests | `references/data.md` |
| A task, Redis, mail, a secret, a customer's URL or a wait in a request | `references/outside.md` |
| A setting, dependency, image, Compose file, CI or the release | `references/release.md` |
| Any Python file | `references/python.md` |

| Trap | Rule | Caught by | Source, how |
|---|---|---|---|
| Django's `transaction.on_commit` runs in whatever schema the connection is in at commit | `orgs.tenancy.on_commit`, or a task's `delay_on_commit` | ruff TID251 | `pulse-celery` |
| `compose.yaml` fixes the project name `pulse` | In any other checkout, no `make` and no `docker compose exec`: they act on the main stack and the checkout it mounts. Run on the host against your own Postgres and Redis | Review | `pulse-testing` running.md |
| Tests keep their database (`--reuse-db`) | After a migration change, run once with `--create-db` | Wrong results only | `pyproject.toml` |
| An endpoint, field, message or example changed without the schema | Regenerate `docs/openapi.yaml` in the checkout you are changing; commit it in the same PR | CI "API schema is current" | ADR 0028; `pulse-django` |
| Deciding by role outside the table | Only `orgs.policy` (`allows`/`require`); each write service checks its own action | `tests/orgs/test_policy.py`, `test_route_actions.py`, `test_every_route.py` | ADRs 0035, 0036; `pulse-django` |
| A change with no audit entry | `audit.recording.record()` in the change's transaction, after its checks; the service's public function in `AUDITED` or `EXEMPT` of `tests/audit/test_guard.py`; an operator act through `orgs.operator_log.record()` | `tests/audit/test_guard.py` | ADR 0044; `pulse-django` |
| A non-member's 404 differs from an unknown slug's | Same status, body and headers (no `Allow`); never a 403 or 401 there; a deleted organization's too, so a new answer given before the membership is read joins `BEFORE_THE_ORGANIZATION` (`core/exception_handler.py`, ADR 0061) | `test_response_contract.py`, `test_every_route.py` | ADR 0026 |
| pre-commit's mypy hook is `language: system` with `pass_filenames: false` | Commit with the project venv on PATH. It checks every file in `[tool.mypy] files`, staged or not: move untracked Python files in those folders aside before a partial commit | Commit fails | `.pre-commit-config.yaml` |
| A status chosen in a view or service | Services raise `core.errors`; `core/exception_handler.py` is the only mapping; no `try/except` in views | Review | ADR 0002; `pulse-django` |

Add a line to the file of its area when a review finds a mistake that could repeat; drop one when a lint or test
starts enforcing it (then change "Caught by").
