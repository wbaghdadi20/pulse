# Traps: Python 3.14 under ruff and mypy strict

| Trap | Rule | Caught by | Source |
|---|---|---|---|
| `from __future__ import annotations`, quoted forward references | Annotations are deferred on 3.14: write them unquoted. Quote only what runs: a base class (`models.QuerySet["Organization"]`), `cast("T", x)`, a `TypeAlias` value | Quotes: ruff UP037 (backup/: review, py313). `from __future__`: review | Dockerfile, CI (3.14), `pyproject.toml` |
| `TypeVar` or `Generic[...]` in new code | PEP 695 is the house form: `def in_each_organization[T](...)`, `paginate_queryset[M: Model]` | ruff UP046, UP047 | `orgs/tenancy.py`, `core/pagination.py` |
| `type Role = ...` (UP040 proposes it) | Keep `TypeAlias` with `# noqa: UP040` where members are read: a `type` alias has no members, so `Membership.Role.OWNER` would raise. Never apply UP040's unsafe fix | Review (UP040 points at it) | `orgs/models.py` |
| `except A, B:` (PEP 758, 3.14) | The formatter writes it without parentheses when there is no `as`; with `as` they are required. backup/ stays 3.13 (`per-file-target-version`), so code moved into backup/ needs the parentheses. An editor that formats through stdin ignores `per-file-target-version` and writes the 3.14 form into backup/ | ruff format; in backup/, CI's `backup` job (backup's tests in its own 3.13 image) | `pyproject.toml`, ADR 0020 |
| `uuid.uuid7()` for an id a client sees | `uuid4` (public ids, sessions, lock tokens, request ids): uuid7 carries its creation time | ruff TID251 | `orgs/models.py`, `accounts/models.py` |
| Calling django-tenants or tenant-schemas-celery from app code | Both are untyped (`ignore_missing_imports`, so every call is `Any`): keep them behind `orgs/tenancy.py` and `orgs/worker.py` | Schema switches: ruff TID251 and `check-tenant-boundaries.py` in CI. Other calls: review | `pyproject.toml`; `pulse-tenancy` |
| A new top-level package | Add it to `[tool.mypy] files` (else the modules nothing imports are never type-checked) and `known-first-party`, and a `COPY <package>/ <package>/` line to the Dockerfile's runtime stage | `tests/test_project_files.py` | `pyproject.toml`, `Dockerfile` |
