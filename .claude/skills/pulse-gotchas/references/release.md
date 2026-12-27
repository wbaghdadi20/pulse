# Traps: settings, dependencies, images, CI, release

| Trap | Rule | Caught by | Source, how |
|---|---|---|---|
| A new numeric setting with no bound | A bound in `core/system_checks.py` (next free `pulse.E0nn`) with its test; a line in `.env.example`, `.env.production.example` and docs/CONFIGURATION.md | Review | ADR 0032 |
| A new required variable | Add it to `.env.example`, `.env.production.example`, both `collectstatic` lines of the `Dockerfile`, `config/settings_typecheck.py`, the `env:` of `ci.yml`, `base_env` in `tests/test_start_checks.py` and `loadtest/compose.compare.yaml`; a MINOR bump in 0.x | CI "Image builds", mypy, `test_start_checks.py`, `test_project_files.py` (the templates) | ADRs 0032, 0042 |
| A service added to `compose.yaml` outside the `demo` profile | It needs a memory limit in `compose.release.yaml` (`${PULSE_<SERVICE>_MEMORY:-<default>}`), a line in `.env.production.example`, and a row in docs/DEPLOY.md's table; Postgres alone has none | `tests/test_project_files.py` | ADR 0053 |
| A service added to `compose.yaml` without `logging: *logging` | Its log would have no end on a host with Docker's default driver. No options beside the driver: another driver refuses those it does not know | `tests/test_project_files.py` | ADR 0017 (amended 2026-12-27) |
| A release host's Compose command typed as `docker compose -f compose.yaml -f compose.release.yaml` | `deploy/release compose` (the `make` targets use it): the overlay requires `PULSE_IMAGE`, `PULSE_DIGEST`, `PULSE_BACKUP_IMAGE` and `PULSE_BACKUP_DIGEST`, which only it supplies, from the names and digests it verified against the release's `release-images.txt`; never put them in `.env` | The overlay refuses at interpolation; `tests/test_release_images.py`, CI `compose` | ADR 0053 (amended 2026-12-18); docs/DEPLOY.md |
| The django-stubs plugin caches what it read from the settings | After changing `config/settings.py`, delete that checkout's `.mypy_cache` when mypy reports errors the code no longer has | Stale mypy errors | `pyproject.toml` |
| An app module imports a dev-only package | The runtime image has `requirements.txt` only | CI "Image works" | ADR 0019 |
| `pip-audit --disable-pip -r requirements-dev.txt` alone | With `--disable-pip` the nested `-r requirements.txt` is not followed: name both files | `tests/test_supply_chain.py` | ADR 0043 |
| Bumping ruff in one place | Its pin in `requirements-dev.txt` equals the ruff-pre-commit rev; Dependabot ignores ruff, so bump both by hand | `tests/test_project_files.py` | ADR 0043 |
| An action by tag, a base image without its digest | `owner/repo@<commit> # vX.Y.Z`; `name:tag@sha256:<index digest>` (`docker buildx imagetools inspect`) | `tests/test_supply_chain.py` | ADR 0043; DEBUGGING.md |
