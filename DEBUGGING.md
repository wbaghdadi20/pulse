# Debugging notes

The method, every time: reproduce it, write down a hypothesis, prove or disprove
exactly that, fix it, add the test that would have caught it.

## Three bugs from this week

### 1. Docker service names were rejected as monitor URLs (D2)

**What I saw.** `POST /monitors/` with `"url": "http://django:8000/ht/"` answered
400 `Enter a valid URL.` The same URL worked from `curl` inside the container.

**What I suspected.** The field used Django's `URLValidator`, and I suspected it
requires a dot in the hostname (a TLD), which Docker service names don't have.

**How I proved it.** In `manage.py shell`, `URLValidator()("http://django:8000/")`
raised `ValidationError` while `URLValidator()("http://django.local:8000/")` passed.
Django's host regex only exempts `localhost`. It also accepts `ftp://`, which a
monitor can't check.

**How I fixed it.** `monitors/validators.py::validate_http_url` uses `urlsplit` and
checks the three things Pulse actually needs: an `http`/`https` scheme, a hostname,
a numeric port. Test: `test_accepts_http_urls_including_docker_hostnames`, which
pins `http://django:8000/ht/` so this cannot regress silently.

### 2. The second open incident answered 500 instead of 409 (D3)

**What I saw.** `POST /monitors/<id>/incidents/` twice: the second call returned a
500 with an `IntegrityError` for `uq_one_open_incident`. In the test suite the
failure also poisoned the rest of the test: Postgres answered every later query
with `current transaction is aborted`.

**What I suspected.** Two separate problems. The partial unique index was doing
its job, but nothing turned the database's "no" into an HTTP answer. And the
failed `INSERT` left the test's wrapping transaction in an aborted state.

**How I proved it.** Two `psql` sessions reproduced the race by hand: B's insert
waited for A's commit, then failed on the constraint (transcript in the README).
For the second problem, printing `connection.needs_rollback` after the failed
insert showed `True`.

**How I fixed it.** `incident_rules.open_incident_for` catches `IntegrityError`, reads
the constraint name from psycopg's `diag` (`core/db.py::violated_constraint`) and
raises `IncidentAlreadyOpen`, which `core/exception_handler.py` maps to 409. The
insert runs inside `transaction.atomic()`, which is a savepoint when a transaction
is already open, so the failure is rolled back to the savepoint instead of
aborting the whole transaction. Test: `test_second_open_incident_is_409_never_500`.
20 concurrent requests gave one 201 and nineteen 409s.

### 3. mutmut was testing the original code, not the mutants (D5)

**What I saw.** `mutmut run` generated 27 mutants for `monitors/incidents.py`, ran
the 62 tests (all green), then stopped: "could not find any test case for any
mutant". The same tests kill every mutant once the setup is right, so something
was wrong with the setup, not the tests.

**What I suspected.** mutmut copies the code into `mutants/` and runs pytest from
there. The tests passed, so they imported *a* `monitors.incidents`. My hypothesis:
they imported the original one from the project root, where nothing is mutated.

**How I proved it.** A throwaway test printed `monitors.incidents.__file__`,
`hasattr(module, "x_decide__mutmut_orig")` and `sys.path[:4]` when run from
`mutants/`. The file was the original, the trampoline attribute was missing, and
`sys.path[1]` was the project root. pytest-django puts the directory holding
`manage.py` on `sys.path` before anything else, so Django imported the real
package first and the copy was never used.

**How I fixed it.** In `pyproject.toml`: `pythonpath = ["."]` so imports resolve
from the rootdir, and `django_find_project = false` so pytest-django stops
searching for `manage.py`. mutmut's own "forced fail" stage then confirmed the
mutants were live, and the first real run killed 27/27.

## Finding a commit with git bisect

Setup: a throwaway branch with ten small commits, one of which changed
`len(results) < n` to `len(results) <= n` in `_last_n_all`, so a streak of exactly
N failures no longer opened an incident. The oracle is the pure incident tests:
`pytest -q -x tests/monitors/test_incidents.py` exits 0 when they pass.

```
$ git log --oneline 2b0a5a3..HEAD
a980a5e docs: keep incidents.py framework-free
d09e738 docs: pointer from errors.py to the exception handler
004d3f7 docs: pointer to pagination settings
b38d65c docs: restate the thin-view rule
c52acc3 refactor: tidy the length guard in _last_n_all
6018141 docs: contrast percentile_cont with percentile_disc
b4f21d6 docs: say where validate_http_url is used
ed363e0 docs: point checks.py at the error_type choices
39673a7 docs: docstring for list_monitors
9c0e7bb docs: note result ordering in incidents.py

$ git bisect start
status: waiting for both good and bad commits
$ git bisect bad                  # HEAD: tests fail
status: waiting for good commit(s), bad commit known
$ git bisect good 2b0a5a3          # last commit known to pass
Bisecting: 4 revisions left to test after this (roughly 2 steps)
[6018141c4d28c2fbc272b7379b94326753dc4203] docs: contrast percentile_cont with percentile_disc
$ git bisect run pytest -q -x tests/monitors/test_incidents.py
Bisecting: 2 revisions left to test after this (roughly 1 step)
[b38d65cb291d2fec2910bff00ce2421c33750db3] docs: restate the thin-view rule
F
Bisecting: 0 revisions left to test after this (roughly 0 steps)
[c52acc3d8855077200a40d6f2636442a700b522c] refactor: tidy the length guard in _last_n_all
F
c52acc3d8855077200a40d6f2636442a700b522c is the first bad commit
 monitors/incidents.py | 2 +-
 1 file changed, 1 insertion(+), 1 deletion(-)
bisect found first bad commit

$ git bisect reset
```

Ten commits, two test runs: bisect halves the range each step, so it needs about
log2(n) runs. Two things bit me on the way. The run command must exit 0 for good
and 1-127 for bad; the first attempt used a script that wasn't executable, the
shell returned 126 and git reported "bogus exit code" and refused to continue.
And the oracle has to work on *every* commit in the range, so it must not depend
on files that only exist at the tip.

## Stepping through with a debugger

`breakpoint()` on the first line of `decide()` and
`docker compose exec api pytest -s tests/monitors/test_incidents.py::test_three_failures_in_a_row_opens`
stops in pdb inside the container (`-s` so pytest doesn't swallow the prompt).
`p results, incident_open` shows the inputs, `n` steps to the next line, `s` steps
into `_last_n_all`, `c` continues. `pytest --pdb` instead drops into the debugger
only when a test fails, which is the one I reach for.

## Shallow vs deep health checks

A **shallow** check says "the process is up and answering": `GET /health` returns
`{"status": "ok"}` without touching anything. A **deep** check says "and the things
I depend on work too": `shop`'s `/ht/` runs a `SELECT 1` on Postgres, a set/get on
the cache and a `PING` on Redis, and answers 500 if any of them fails.

Both are right for different readers. A load balancer or Kubernetes decides
whether to send traffic or restart the container, and it should act only on what
the container itself can fix: Kubernetes' liveness probe is shallow by design,
because restarting a healthy process when the database is down makes an outage
worse. Its readiness probe may be deeper, because "don't send me traffic" is a
safe thing to say when a dependency is gone.

A monitor like Pulse wants the deep view, but it has to judge rather than obey.
Deep checks report every component, and a laptop deployment or a partial outage
will show components failing that users never notice: file storage, migrations,
a Celery queue. If Pulse marked `shop` down whenever `/ht/` said 500, every such
component would become a page. That is why a monitor can carry **JSON
assertions**: Pulse asks `/ht/` for JSON, ignores the status code, and checks only
the keys the operator listed, `Database(alias='default')` and the Redis entry
for `shop`. The deep check still tells the truth about every component; Pulse
decides which truths matter. Stopping `shop-redis` turns both the cache and
Redis entries red and the assertion fails, while `/health` stays 200: the demo
for Checkpoint 1.

So when should a health check say "down"? When the service cannot do its job for
users. Dependencies on the main request path belong in the deep check. Optional
or background components belong in the report but should not flip the verdict,
and the thing reading the check should be able to say which is which. The
ticket's common mistake is the right summary: asserting every key is just the
deep check again.

**Read real code.** django-health-check's `HealthCheckView` (`health_check/views.py`)
runs every check concurrently with a per-check timeout, answers 500 if any raised,
and renders JSON as one key per check using `repr(check)`, which is why the keys
look like `Database(alias='default')`. The Redis check in `health_check/contrib/redis.py`
just calls `ping()` and maps connection errors to `ServiceUnavailable`. Kubernetes'
probe docs are the clearest statement of the liveness/readiness split.

## When a supply-chain check fails

CI audits the pinned packages and scans the runtime and backup images
([ADR 0043](docs/adr/0043-supply-chain-checks.md)). A failure there is about a
dependency, not the change itself, unless the change added or moved a pin. The
same failure turns every open PR red, and the weekly run on `main` e-mails it.

**Reading pip-audit.** The step "Known vulnerabilities in the packages
(pip-audit)" prints one line per finding: package, installed version, advisory
id, and the versions that fix it. It also fails, with an error and no table, when
PyPI or OSV cannot be reached: run the job again. Locally, in any checkout, with
the project's venv:

```bash
pip-audit --strict --no-deps --disable-pip --progress-spinner off -r requirements.txt -r requirements-dev.txt
```

`--no-deps --disable-pip` reads the pins as written, without installing anything,
`--strict` fails on a line it cannot audit instead of skipping it, and the two
`-r` name both files: with `--disable-pip`, the `-r requirements.txt` inside
`requirements-dev.txt` is not followed, and Django would go unchecked.

**Reading Grype.** The step "Image has no fixable high or critical vulnerability
(grype)" prints a table: package, installed version, the version that fixes it,
its type (`deb` for Debian packages, `python` for a wheel, `binary` for CPython
itself, `go-module` for restic's Go and its modules), the advisory and its
severity. Only a High or Critical with something in _FIXED IN_ fails. It also
fails when Grype's database cannot be downloaded: run the job again. Locally, from the checkout, on the host:

```bash
docker build --tag pulse:scan .
docker run --rm --volume /var/run/docker.sock:/var/run/docker.sock --volume "$PWD/.grype.yaml:/grype.yaml:ro" anchore/grype:v0.122.1@sha256:661583704a253c0448ed63998b5ea2cd9d5a76ee71eedc4aed439b8ce3e93a1c pulse:scan --config /grype.yaml --only-fixed --fail-on high
docker image rm pulse:scan
```

The first builds the runtime image as CI does (`docker build --tag backup:scan
backup` for the backup image). The second runs Grype in a container: the Docker
socket lets it read the image you just built, the second `--volume` hands it the
exceptions file read-only, `v0.122.1` is the version CI's log prints in its
"Grype" line, pinned by its digest: the socket makes the container root on the
host, so it runs only those exact bytes. When CI's version changes, print the
new digest with `docker buildx imagetools inspect anchore/grype:<version>` (the
first `Digest:` line). `--only-fixed` drops findings with no fix and
`--fail-on high` exits 2 on a High or Critical, as CI does. The last removes the
image.

**The way back to green, in this order:**

1. A Python package: bump its pin to a fixed version in the file that has it,
   `pip install <package>==<version>`, and run the tests.
2. A base image: merge Dependabot's digest PR. It checks daily but offers a new
   digest only once it is 7 days old. If there is none yet, print the current
   digest with `docker buildx imagetools inspect
   python:3.14-slim` (or `postgres:16`), copy the first `Digest:` line's
   `sha256:...` into every `FROM` naming the image, and open a PR. If no digest
   has the fix yet but Debian has published it (a `deb` row whose _FIXED IN_ ends
   in `+deb13uN`), pin the runtime image's packages to it in the `base` stage of
   the `Dockerfile`, under a comment naming the advisory:

   ```dockerfile
   RUN apt-get update \
       && apt-get install --yes --no-install-recommends --only-upgrade \
           login.defs=1:4.17.5-0+deb13u1 passwd=1:4.17.5-0+deb13u1 \
       && rm -rf /var/lib/apt/lists/*
   ```

   `--only-upgrade` installs nothing the image lacks, and `<package>=<version>` is
   _FIXED IN_ copied as printed. The digest PR that brings those versions removes
   the `RUN`: once the digest is newer, apt refuses the downgrade and the build
   fails until it goes.
3. The backup image: run the job again. It installs Debian's updates at build
   time, so a fix Debian has published is picked up by the next build. A host
   runs the released `pulse-backup`, so the fix reaches it with the next release.
   A `go-module` row there is restic, built from source in the `golang` stage of
   `backup/Dockerfile`. In this order: a restic release with the fix (its tarball's
   URL and the sha256 from its `SHA256SUMS`, whose signature you check, and drop
   each `go get` the new `go.mod` already meets); for `stdlib`, the `golang`
   image's tag and digest, as in step 2; for any other module, `go get <module>@v<fixed>`
   before `go run build.go`. Then `docker run --rm backup:scan restic version`
   prints the Go it was built with.
4. No fix for the version Pulse uses. Grype counts a fix in a later Python minor as
   a fix: `python ... 3.14.11 ... 3.16.0 ... binary` at High fails although no
   3.14 release has it. Only then add an exception, reviewed as a security
   change, with a reason and a date at most 30 days ahead:
   - Grype: in `.grype.yaml`, replace `ignore: []` with a list, one entry per
     advisory, each under its comment:

     ```yaml
     ignore:
       # until 2027-01-09: fixed only in Python 3.16; renew or remove
       - vulnerability: CVE-2026-00000
         package:
           name: python
           type: binary
     ```

   - pip-audit: in `ci.yml`'s audit step, a line `ignore+=(--ignore-vuln <id>)`
     after `ignore=()`, under `# until YYYY-MM-DD: <reason>`.

   `tests/test_supply_chain.py` fails on an exception without that comment, or
   once its date has passed: then look again, and remove it or renew it with a
   new reason.

**The weekly image scan opened an issue** (`image-scan.yml`, Mondays at 05:23
UTC and on demand; label `image-scan`). The scan never blocks a pull request, a
merge or a release; its run is red, and on the schedule the `report` job comments
on the open issue with the same title or opens it. Each image's job summary says
what it found, and its log lists the findings. Two issues, never mixed:

- _Weekly image scan: fixable vulnerabilities in what production runs_: its table
  reads as Grype's above, one section per image. The way back:
  - one of the newest release's `pulse` or `pulse-backup`: the fix is in `main`
    once step 1, 2 or 3 is done there; then a PATCH release (README, _When to
    release_). A host that runs it gets it at its next upgrade;
  - one of `compose.yaml`'s postgres or redis: step 2 above for its digest
    in `compose.yaml` (Dependabot watches it), then a PATCH release, since hosts
    run the release's `compose.yaml`, and the scan reads that release's, so the
    issue stays until the PATCH release is out. With no fixed digest yet, nothing to do but
    wait for upstream, and each week's run comments again: that is the known
    limit (ADR 0053).
- _Weekly image scan: could not complete_: an image could not be pulled, Grype
  failed without a finding (its database could not be downloaded, say) or left
  no readable report, or the list of images could not be made. Each line names
  the image and the step. What it could not check is not known to be clean. Run
  it again (_Actions_ tab, _Image scan_, _Run workflow_ on `main`); if it fails
  the same way twice, read that step's log: a pull that fails every time is a
  registry problem (the release's images moved or were deleted), not a
  vulnerability.

Close an issue once a later run is clean; the scan never closes one. Who acts on
it, and how fast, is acksession's (docs/HANDOVER.md). A run on demand opens or
comments on an issue only with `report` ticked.

**A pin test fails.** `test_every_action_is_pinned_to_a_commit_with_its_version`
names the file and line of a `uses:` that is not `owner/repo@<40 hex> # vX.Y.Z`;
`test_every_base_image_is_pinned_by_digest` names a `FROM` or compose `image:`
without `@sha256:`; `test_dependabot_watches_every_manifest` names a directory
that gained a requirements file, Dockerfile or compose file Dependabot does not
watch: add it to `.github/dependabot.yml`.

## A container was killed for its memory

On a release host each container but Postgres has a memory limit
(`compose.release.yaml`, [ADR 0053](docs/adr/0053-deployment-artefact.md)). Past
it the kernel kills the process; Docker restarts it (`unless-stopped`). Signs: a
restart nobody asked for, a worker's check missing, a delivery left `sending`.
Typed on the host, in the checkout:

```bash
for service in api worker deliveries scheduler beat redis backup; do echo "$service $(docker inspect --format '{{.State.OOMKilled}} {{.RestartCount}}' "$(deploy/release compose ps --quiet $service)")"; done
```

For each service it prints whether its last end was a kill for memory (`true`)
and how many times it was restarted. Then what each uses now, against its limit:

```bash
docker stats --no-stream --format '{{.Name}} {{.MemUsage}}'
```

Raise that service's `PULSE_<SERVICE>_MEMORY` in `.env` (docs/CONFIGURATION.md),
then `make up`; undo: the old value, then `make up`. A worker that is killed often:
lower `PULSE_WORKER_CONCURRENCY` or raise its memory with it. Check the host still
leaves Postgres room (`free -m`). An OOM kill in production is a signal to revisit
the defaults (ADR 0053).

## Postgres's shared memory fills up

First sign: a backup fails and `backup` turns unhealthy, since its dump needs 30 MB
more while it runs. Its log line `dump failed` names `could not resize shared memory
segment ... No space left on device`. The same error can then stand in Postgres's log
or behind a 500, perhaps followed by `terminated by signal 11` and a minute in which
nothing reaches the database. Postgres keeps statistics about every organization's
tables in `/dev/shm`, about 40 KB per organization, with the memory of parallel
queries and of a dump beside them
([ADR 0053](docs/adr/0053-deployment-artefact.md), amended 2026-12-26). How full it
is, typed on the host, in the checkout:

```bash
deploy/release compose exec postgres df -h /dev/shm
```

(in development, `docker compose exec postgres df -h /dev/shm`). `Size` is
`compose.yaml`'s `shm_size`, 256M; `Used` is 1M on a new installation and grows in
steps that double. If `Used` stays above 128M while no dump, `VACUUM` or restore
runs, raise `shm_size` in a pull request: it counts towards the host's memory, so
check `free -m` first. The new value recreates the `postgres` container on its volume, a
few seconds without a database. Never lower it below `Used`: Postgres then does not
start, with the same error in its log, until the old value is back.

## A release host refuses: not upgrading

Every `make` target of a release host that starts, runs or migrates the release's
containers, and `deploy/release compose`, runs a release only on the digests its
`release-images.txt` lists, checked against the registry's tags first ([ADR 0053](docs/adr/0053-deployment-artefact.md), amended
2026-12-18). A refusal ends `not upgrading; nothing was started or migrated`:
nothing ran, and the version that runs keeps serving. docs/DEPLOY.md, _Running
one_, step 3, says what each cause means. To see which side disagrees, typed on
the host, in the checkout (each reads only):

```bash
git remote get-url origin
curl --fail --silent --show-error --location https://github.com/<owner>/pulse/releases/download/v0.3.0/release-images.txt
docker buildx imagetools inspect ghcr.io/<owner>/pulse:v0.3.0
cat .release-images
```

`git remote get-url origin` names the repository whose releases are read: it must
be the one the releases are published in. `curl` prints that release's file
(`v0.3.0` stands for the version in `.env`, `<owner>/pulse` for the origin's
owner and name); `curl: (22) … 404` means the release, or its file, does not exist.
`imagetools inspect` prints, on its `Digest:` line, the digest the registry's tag
names now (`ghcr.io/<owner>/pulse` stands for the image's name in that file, or
`PULSE_REGISTRY/pulse` with a mirror); when it differs from the file's, the tag was moved:
do not upgrade, and tell whoever cuts releases. `.release-images` lists what this
host verified before, one `<version> <image> <name> <digest>` line each; a missing file
means nothing was verified yet.

## A script gets 401 or 429 with its key

A key's 401 is the same answer, body and headers, whether the key is mistyped,
unknown, revoked, expired or another organization's: the caller cannot tell them
apart, on purpose. The log and the key list can.

**Read the request's lines.** Ask the script for the answer's `X-Request-ID`, or
send one (`-H 'X-Request-ID: deploy-check-1'`), then:

```bash
docker compose logs --no-log-prefix api | jq -R -c 'fromjson? | select(.request_id == "deploy-check-1")'
```

`status` is on the `request finished` line. A request let in with a key carries
`api_key_id` and `api_key_prefix` on every line; a refused one carries neither.

**Which 401 or 429 it is:**

| Answer | Lines carry the key? | What happened |
| --- | --- | --- |
| 401, `Invalid or expired token.` | no | Mistyped, cut short, or a bad checksum: refused before any lookup and not counted. Or any key sent outside `/t/<slug>/` |
| 401, `Invalid or expired token.` | no | Well formed but no usable key of this organization: unknown, revoked, expired, or another organization's. Counted against the address (below) |
| 429 without `limit` | no | The address sent 10 well-formed keys that were no usable key in this minute (`PULSE_WRONG_KEY_LIMIT_PER_MINUTE`). Every key from it, a valid one too, gets 429 before any lookup until the minute ends; `Retry-After` says when |
| 429 with `"limit": "api_key_requests_per_minute"` | yes | This key sent more than 120 requests this minute, refused ones (403, 404, 400) included |
| 429 with `"limit": "organization_requests_per_minute"` | yes | All the organization's keys together sent more than 600 this minute |
| 429 with `"limit": "long_reports_at_once"` | yes | A reliability report that takes long, while another long request runs. `long_report_refused` in the log says whose: `place` is `organization` for one of its own reports, `process` for a "check now", a slow lookup or another organization's report. Ask for one page after the other ([ADR 0065](docs/adr/0065-reports-by-time.md), part 6) |

The two 401s differ only in the counter. The failures an address has this minute
are in Redis database 1, one counter per address and minute:

```bash
docker compose exec redis redis-cli -n 1 --scan --pattern ':1:rl:badkey:*'
```

It prints names such as `:1:rl:badkey:203.0.113.9:29948778`; `redis-cli -n 1 get`
with one of them prints the count.

**Which key it is.** The script's key starts with `pulse_key_` and its next 8
characters are its `prefix`. The owner or an admin lists every key, revoked ones
too, with `revoked_at`, `expires_at` and `last_used_at`:

```bash
curl -s 'localhost:8100/t/my-team/api-keys/?revoked=true' -H "Authorization: Bearer $TOKEN" | python3 -m json.tool
```

No entry with that prefix: the key is another organization's, or was deleted 90
days after it ended (docs/OPERATIONS.md, _Ended API keys_). `revoked_at` or a past `expires_at`:
make a new key. `last_used_at` moves at most once a minute.

## Every change answers 500 in one organization

Reads work, but every change in one organization (a monitor, a team, an invite, a
key) answers 500, and the api's log has an ERROR line from `django.request` with
that request id whose `exc_info` ends with `relation "audit_events" does not exist`. Every change writes an audit entry
in the organization's schema, in its own transaction
([ADR 0044](docs/adr/0044-audit-log.md)): a schema that has not been migrated to
the code that runs lacks the table, so the change rolls back.

**Which schemas are behind.** On the host, in the checkout the stack runs from:

```bash
make releases
```

One line per schema, `<schema> (<slug>): <release>, <state>`, as
`org_2 (acme): 0.2.0, ready`. The organization's line shows an older release than
the others, or `migrating`, and the command ends with an error counting them.

**Fix.** Migrate every schema that is behind, oldest first; schemas already at the
code's release are left as they are:

```bash
make migrate
```

It prints each schema it migrates and stops at the first that fails, naming it.
Run `make releases` again: every line `ready` at the release that runs. Changes in
that organization work again at once; nothing is lost, since the refused changes
were rolled back. No undo is needed: the migration only adds tables, which the
previous release ignores ([ADR 0041](docs/adr/0041-releases-that-stay-compatible.md)).

## A monitor disappeared

A monitor is gone from the list and its URL answers 404, and nobody remembers
deleting it. A deletion keeps the monitor and its history until its
`purge_after` ([ADR 0048](docs/adr/0048-soft-deleted-monitors.md)), and writes
an audit entry naming who deleted it.

**Which monitors are deleted, and by whom.** On the host, in the checkout the
stack runs from:

```bash
make psql
```

then, in `psql`, for Acme (`slug = 'acme'`; the first line puts the session in
its schema):

```sql
SELECT format('SET search_path TO %I', schema_name) FROM organizations WHERE slug = 'acme' \gexec
SELECT id, name, deleted_at, purge_after FROM monitors WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC;
SELECT at, actor_email, actor_role, target_id, changes FROM audit_events WHERE action = 'monitor.deleted' ORDER BY at DESC, id DESC LIMIT 20;
```

The first `SELECT` lists the deleted monitors, newest deletion first; the second,
who deleted which (`target_id` is the monitor's id) and, in `changes`, the
incidents the deletion closed. `\q` leaves. Nothing here changes anything.

**Getting it back.** Until its `purge_after`, whoever may delete it (its team's
lead, an admin or the owner) restores it with its history. With `$TOKEN` set as
in the README's first steps, from any shell that reaches the API (here the local
stack, organization `acme`):

```bash
curl -s -H "Authorization: Bearer $TOKEN" 'localhost:8100/t/acme/monitors/deleted/' | python3 -c 'import json, sys; [print(m["id"], m["name"], m["deleted_at"], m["purge_after"]) for m in json.load(sys.stdin)["results"]]'
curl -s -X POST -H "Authorization: Bearer $TOKEN" localhost:8100/t/acme/monitors/<id>/restore/ -w '\n%{http_code}\n'
```

The first lists the deleted monitors that can still be restored (id, name, when
deleted, restorable until), newest first, 20 at a time. The second restores the
one whose id replaces `<id>`: 200 and the monitor; 404 if it is past
`purge_after` or already live; 409 if a live monitor has its name (rename that
one first). Undo: `DELETE` it again (`curl -s -X DELETE -H "Authorization:
Bearer $TOKEN" localhost:8100/t/acme/monitors/<id>/`), which starts a new grace
period.

## An organization's checks and alerts stopped

Its monitors are no longer checked, nothing of it is sent, and the worker's lines
for it read `task_not_run_organization_deleted: <task>`. The organization is
deleted ([ADR 0061](docs/adr/0061-deleted-organizations.md)): every task of it
stops where it starts, whenever it was queued, and beat's tick, the roll-up and
the key cleanup leave it out. Its data stays until its `purge_after`.

**Which organizations are deleted.** On the host, in the checkout the stack runs
from:

```bash
make psql
```

then, in `psql`:

```sql
SELECT slug, public_id, deleted_at, purge_after, delete_reason FROM organizations WHERE deleted_at IS NOT NULL ORDER BY deleted_at DESC;
```

One line per deleted organization, newest deletion first: when, until when it can
be restored, and why (`deleted` by its owner, `last_member_left`). `\q` leaves.
Nothing here changes anything.

**`make migrate` printed `not migrated: deleted, and its schema no longer
exists`**, with a WARNING `schema_missing_not_migrated` naming the organization:
its grace period is over and its schema was dropped by the purge, its row kept.
The run went on with the others; nothing is to be done, and `make releases`
names it as `deleted, its schema gone: skipped` without failing. An organization
that has no schema while it is active, or deleted but still within its grace
period (its owner may still restore it), is a failure instead: `migrate_all`
stops there, naming it, and `make releases` fails on it. Its schema was lost by
something other than the purge: restore it from a dump
([docs/RESTORE.md](docs/RESTORE.md)).

**A restored organization's status page still answers 404**, while its other
URLs answer again. The page's cache still holds the deletion's marker: Redis
failed when the restore committed (up to 300 s), or a status request read the
organization just before the restore committed (up to
`PULSE_STATUS_CACHE_SECONDS`, 15 s by default). It clears itself within those
times; nothing else is wrong.

## make restore-organization refuses

A refusal is one line and changes nothing; an error nobody expected is a traceback, and
changes nothing either. After `CONFIRM=yes` it is also in
`make operator-log`, as `organization.restore_refused` with the outcome below
([ADR 0061](docs/adr/0061-deleted-organizations.md), amended 2026-12-26).

| It says | Outcome | What to do |
| --- | --- | --- |
| `No organization <id>.` | `unknown` | the id is not one of this installation's: list the deleted ones with the SQL of _An organization's checks and alerts stopped_, above |
| `... is not deleted: nothing changed.` | `not_deleted` | nothing: someone restored it already (`make operator-log ORG=<slug>` says who). The command succeeds |
| `... was deleted at another time, <time>` | `other_deletion` | it was restored and deleted again since the plan: run the plan again, and ask whether that later deletion was meant |
| `... is past its purge_after, <time>` | `grace_over` | nothing in Pulse brings it back, and the next purge removes it. A dump made before that keeps its data (`make backup` makes one now) |
| `... was purged at <time>` | `purged` | its data is gone from this database, and one purged organization cannot be brought back from a dump yet ([docs/RESTORE.md](docs/RESTORE.md), B3); a dump made before then still holds it |
| `... its schema <name> is missing` | `schema_missing` | something other than the purge dropped it: bring its schema back from a dump ([docs/RESTORE.md](docs/RESTORE.md), B), then run this again |
| `... has no owner with an account that can log in` | `no_owner` | its owner's account was deleted, or deactivated (`user.deactivated` in `make operator-log`). Restored, nobody could run it: not built (ADR 0061, _Known limits_ of the amendment). It is purged at its `purge_after` |
| `Organizations are busy: run it again.` | `busy` | the purge, `make migrate` or the owner's own restore held a lock longer than `PULSE_SIGNUP_LOCK_TIMEOUT_MS`: run it again |
| a traceback | `failed`, with the error's class in `error` | run the plan again: it says whether the organization is still deleted. `DeadlockDetected`: another change held the same rows, run it again. `UndefinedTable`: its schema lacks a table: `make releases` says whether `make migrate` stopped on it. Lost connection: Postgres's log; if the event could not be written either, `operator restore not recorded` is on the terminal that ran it and nowhere else: copy it into the request |

## A deleted monitor is not purged

A monitor past its `purge_after` (stored at its deletion, whatever
`PULSE_GRACE_DAYS` says now) is still in the database. The purge runs at 03:30 UTC
and leaves a monitor for a later run, with a line saying why, while its last days are
not stored yet or a delivery about it is being sent under its lease
([ADR 0059](docs/adr/0059-purge.md)). What the last runs said, on the host, in the
checkout the stack runs from:

```bash
docker compose logs worker | grep "purge"
```

- `purge: purge off; ...`: `PULSE_PURGE_ENABLED=false` in `.env` (every start
  warns `pulse.W004`).
- `purge of monitor 12 in acme (<public id>) waits: daily figures not stored
  yet`: the hourly roll-up has not stored the day of its deletion. Its own line
  comes every hour (`docker compose logs worker | grep "rolled up"`); if it
  stopped, `docker compose ps` shows whether `worker` or `beat` is down.
- `purge of monitor 12 in acme (<public id>) waits: deliveries in flight`: a
  worker is sending a delivery about it under its lease. The lease ends within
  minutes (a webhook's in under a minute, a mail's within a few); the next run
  purges it, and ends the delivery `skipped`, `monitor_deleted`, if the worker
  never recorded. If it waits every night, look for a delivery `sending` with a
  lease far ahead: in `make psql`, for Acme,

  ```sql
  SELECT format('SET search_path TO %I', schema_name) FROM organizations WHERE slug = 'acme' \gexec
  SELECT id, notification_id, destination_id, lease_expires_at, clock_timestamp() AS now FROM deliveries WHERE status = 'sending' ORDER BY lease_expires_at;
  ```

  (_An alert did not reach a destination_).
- `purge of destination 4 in acme (<public id>) waits: deliveries in flight`: the
  same for a deleted destination, with `destination_deleted`; the query above
  finds the delivery by its `destination_id`.
- `purge failed for monitor 12 in acme (<public id>)` with a traceback just
  before it: that monitor's transaction rolled back; the others were purged.

An emptied destination (`purged_at` set) that stays is not stuck: it is kept, by
name, while a delivery names it (docs/OPERATIONS.md, _The purge_).

To see what the next run would do, without changing anything: `make
purge-dry-run`. To run it now: `make purge` (docs/OPERATIONS.md, _The purge_).

## A deleted organization is not purged, or its slug not released

A deleted organization past its `purge_after` is purged first in the same nightly
run ([ADR 0059](docs/adr/0059-purge.md), _Part 4_); `docker compose logs worker |
grep "purge"` (as above) shows why one is left:

- `purge of organization <public id> (globex) waits: being migrated`: `make
  migrate` was migrating its schema at that moment; the next night purges it.
- `... waits: its row is locked by another transaction`: someone was trying to
  restore it at that moment (a restore locks the row while it checks who asks);
  the next night purges it unless it was restored.
- `purge of organization <public id> (globex) failed`, with a traceback just
  before it, ending `public holds monitors: no schema is dropped while it does`: a
  tenant table is in `public` (_A process stops at start with pulse.E042_, which
  says how to move it away); nothing was dropped. Ending `its schema is not
  org_<id>`: the row's `schema_name` is not `org_<its id>`, which
  `ck_organization_schema_name_is_id` refuses, so someone changed the constraint or
  the row by hand; nothing was dropped.
- `purge off: organization <public id> (globex) left as it is`: the switch is off
  (`PULSE_PURGE_ENABLED=false`).

A purged organization's slug answers 409 at sign-up until its hold is over
(`PULSE_SLUG_REUSE_DAYS` after the purge, unless an operator held it for ever):
`make slug-holds` lists it with its state and until when. The first run after the
hold logs `slug of organization <public id> released`; from then on the slug signs
up a new organization.

## A process stops at start with pulse.E042

api, worker, deliveries, scheduler and beat stop at start, and the log names a
table: `(pulse.E042) public.monitors has the name of a tenant app's table`. A table
(or view) of that name is in `public`. Postgres skips a schema of `search_path` that
does not exist, so a statement in a dropped organization's schema would read and
write it instead of failing; Pulse refuses to serve until it is gone
([ADR 0059](docs/adr/0059-purge.md), _Part 3_). A migration run in a schema that did
not exist, or a statement typed in `make psql` without `SET search_path`, makes one.

**What it is.** In `make psql`, typed in the checkout on the host (the table's name
from the log):

```sql
SELECT c.relname, c.relkind, pg_get_userbyid(c.relowner) AS owner, (SELECT count(*) FROM public.monitors) AS rows FROM pg_class c WHERE c.relnamespace = 'public'::regnamespace AND c.relname = 'monitors';
```

`relkind` is `r` for a table, `v` for a view; `rows` says whether anything was
written to it. Rows there belong to no organization: find out which statement
wrote them before going on.

**Fix.** Rename it out of the way, in `make psql`:

```sql
ALTER TABLE public.monitors RENAME TO monitors_found_in_public;
```

(`ALTER VIEW` for a view.) Then `make up`: the processes start. Undo: `ALTER TABLE
public.monitors_found_in_public RENAME TO monitors;`. Drop it once nothing in it is
needed: `DROP TABLE public.monitors_found_in_public;`, no undo but a backup.

`pulse.W005` at start (`public was not checked for tenant tables`) means the
database did not answer: the process starts, and the check runs at its next start.
`manage.py check --database default` runs the same check on demand.

## Mail is not arriving

Pulse hands each message to one SMTP relay and records what the relay said
(docs/OPERATIONS.md, _Sending mail_). Find which side it stopped on.

**Try the relay now**, from the host, in the repository's folder:

```bash
make send-test-email TO=<your address>
```

| It ends with | What happened | What to do |
| --- | --- | --- |
| `mail is off: PULSE_EMAIL_HOST is empty` | no relay is set | docs/OPERATIONS.md, _Sending mail_, steps 3 and 4 |
| `relay answered 250` and the relay's words, then a `Message-ID` | the relay took it | not in the mailbox: look in its spam folder, then the relay's dashboard for that Message-ID (a bounce after acceptance is only there); a spam verdict is the domain's SPF, DKIM or DMARC (step 6) |
| `MailRefused: 535` and the relay's words, or any `MailRefused` with the ERROR line `mail refused: the relay refused Pulse's login or sender` | the relay refused Pulse's login or its sender | `PULSE_EMAIL_USER`, `PULSE_EMAIL_PASSWORD`, `PULSE_EMAIL_FROM`: the sender must be an address the relay lets this login send as |
| `MailRefused: 550` (any 5xx) and the relay's words | the relay refused that recipient for good | the address, or the relay's rules for it |
| `MailRefused: 450` (any 4xx) and the relay's words | the relay said "not now" | send again later; a relay limit is often the cause |
| `MailUnavailable: mail relay unavailable: no secure connection: SMTPNotSupportedError STARTTLS extension not supported by server.` | `starttls` against a relay, or a port, that does not offer it | the relay's port for STARTTLS (usually 587), or `tls` with its TLS port (usually 465) |
| `MailUnavailable: mail relay unavailable: no secure connection: SSLCertVerificationError` and the reason | the relay's certificate is not valid for `PULSE_EMAIL_HOST` (another name, expired, or not signed by a known authority) | `PULSE_EMAIL_HOST` must be the name on the relay's certificate, not an address or an alias |
| `MailUnavailable: mail relay unavailable: the relay offers no login`, then what to check | the relay answered but offers no AUTH, while `PULSE_EMAIL_USER` and `PULSE_EMAIL_PASSWORD` are set: often a port meant for other servers (25), or a relay that lets this host send without a login | the relay's submission port (`PULSE_EMAIL_PORT`), or leave the login and password blank if the relay allows this host without one |
| `MailUnavailable: mail relay unavailable:` then `ConnectionRefusedError`, `TimeoutError` or `gaierror` | nothing listens there, nothing answered within 10 s, or the name does not resolve | `PULSE_EMAIL_HOST`, `PULSE_EMAIL_PORT`, and whether the host may reach the relay out (a firewall often blocks 25 and 465) |

The relay's words are cut to 200 characters, with the recipient's address and the
login replaced by `[...]`.

**What Pulse's own messages became.** Each `core.mail` line, in the worker's log
(the test command's are in the `api` log):

```bash
docker compose logs --no-log-prefix worker | jq -R -c 'fromjson? | select(.logger == "core.mail")'
```

`mail sent` has the `Message-ID`, the recipient's domain, the kind and the relay's
`reply_code`; `mail refused` adds `reply_text` and `permanent`; `mail relay
unavailable` adds `error` and `detail`; `mail held back: over a limit` has
`retry_after_s`. A refused login or sender, a missing STARTTLS, a certificate
that fails and a relay that offers no login are at `ERROR`.

**The record.** `make psql`, then:

```sql
SELECT result, reply_code, count(*) FROM outgoing_mail WHERE created_at > now() - interval '1 hour' GROUP BY result, reply_code ORDER BY result, reply_code;
```

Many `rate_limited`: `PULSE_EMAIL_MAX_PER_MINUTE`, or one organization's 100 an
hour (add `organization_id` to the query). An alert that finds a limit full waits
before it gets here and leaves no row: look for `delivery_rate_limited` in the log of
`deliveries` ([below](#an-alert-did-not-reach-a-destination)). `mail held back: the limits' lock was
busy` in the log: other messages held the reservation lock 2 s, or this worker stopped
for 5 s while it held it (Postgres then logs `terminating connection due to
idle-in-transaction timeout`); nothing was recorded, and it is tried again. `mail held
back: the database did not finish the reservation`: Postgres restarted or the connection
was lost right then; the same, except that a `sending` row is left when the reservation was
committed and only Postgres's answer was lost. A `sending` row more than a few minutes old:
that, or a worker was killed while
the relay talked, or reached its hard time limit, or Postgres was away when it had the
answer (`mail result not recorded`); it counts like a sent message
for its minute and its hour, and stays until it is deleted, 30 days on. `\q`
leaves `psql`.

**An invite that never arrived.** `GET /t/<slug>/invites/` shows its
`mail_status`. `queued` for more than about 30 minutes: its task was lost (a worker
killed mid-send, or the broker down when it was queued; a mail that did go has a
working link); `refused`: the relay refused the address for good; `not_sent`: mail was
off, or the retries ran out. For each, `POST /t/<slug>/invites/<id>/resend/` mails a new link (README, _People_). The
task's lines carry the invite id and round, never the address:

```bash
docker compose logs --no-log-prefix worker | jq -R -c 'fromjson? | select(.logger == "orgs.invite_mail")'
```

`invite mailed` is the relay's acceptance; `invite mail refused` (WARNING) a
permanent refusal; `invite mail not sent` (ERROR) the retries spent, with the
relay's own line from `core.mail` just before it; `invite mail not sent: the invite
changed` a task for an invite since revoked, used, expired or resent, or a copy of a
message already run (ADR 0050, _Amended 2026-12-28_), which is normal.

**A password reset that never arrived.** The person asks again
(`POST /password-reset`, 3 an hour per email by default). The task's lines carry the
user id, never the address:

```bash
docker compose logs --no-log-prefix worker | jq -R -c 'fromjson? | select(.logger == "accounts.password_reset")'
```

`password reset mailed` is the relay's acceptance; `password reset not mailed`
(WARNING) a permanent refusal or the retries spent; `password reset not sent: a newer
link or reset` a copy of a message already run, or a request answered by a newer
link's mail, which is normal. With no `password reset mailed` before it, a worker was
killed before the relay had the mail (ADR 0050, _Amended 2026-12-28_, Known limits).
`password reset not sent: asked over a day ago` a message that waited that long.

**In development** every message is on Mailpit's page, http://127.0.0.1:8025, and
nothing reaches a real mailbox. No page: `make up` (`mailpit` is in the `demo`
profile).

## Redis is down

`/ready` answers 503 with `"redis":"failed"`. It also happens when Redis hangs: the container
runs and answers nothing. What people see meanwhile, and what keeps working: README,
_While Redis is down_. In short: pages and reads answer, nobody new can sign in (503), and
nothing is checked or alerted. Everyone signed in stays so.

The commands are typed on the host, in the checkout the stack runs from. On a release host,
write `deploy/release compose` for `docker compose`.

1. Confirm it, and see which case it is:

   ```bash
   curl -s localhost:8100/ready
   docker compose ps --all redis
   timeout 5 docker compose exec redis redis-cli ping
   ```

   `Exited`: it stopped. `Up`, and the last command prints nothing for 5 s: it hangs, even if the
   state says `healthy` (Docker needs over a minute to notice). `PONG` with a failed `/ready`: Redis
   is well and Pulse does not reach it; check the hosts in `CELERY_BROKER_URL` and
   `PULSE_REDIS_URL`. `PONG` with `/ready` at 200, while logins answer 503: _Redis refuses writes_,
   below.
2. Look for the reason: `docker compose logs --tail 50 redis`. Killed for its memory:
   _A container was killed for its memory_.
3. Restart it. This also ends a hang. The queue is on the `redisdata` volume and comes back:

   ```bash
   docker compose restart redis
   ```

   Nothing else needs a restart: the api tries again every 5 s, and `worker`, `deliveries`,
   `scheduler` and `beat` connect again by themselves, up to about 30 s later (measured after
   4 minutes without Redis: 31 s until monitors were checked again). There is nothing to undo. One
   that ended meanwhile (`Unrecoverable error` in its log) was started again by Docker.
4. Check that it is over:

   | What | Expect |
   | --- | --- |
   | `curl -s localhost:8100/ready` | 200, at once |
   | `curl -s localhost:8100/ready/pipeline` | `{"status":"ok"}`, within about 2 minutes |
   | `make status ORG=<slug>` | no `unknown`, within about 2 minutes for monitors checked every minute |
   | `docker compose exec redis redis-cli -n 0 llen celery` | near 0, or falling |
   | `docker compose exec redis redis-cli -n 0 llen deliveries` | the same |

Alerts recorded during the outage are sent by the sweep, within about 3 minutes of its end
(_An alert did not reach a destination_ for one that is not). Missed checks are not made up:
their hours show as `no_data`. Mail that waited in the queue and was lost with it (a reset link, an
invite) is asked for again.

### Redis refuses writes

It answers reads and a `PING`, so `/ready` stays 200, and everything else is as above. The api's log
has Redis's own words, after `redis_unavailable`:

```bash
docker compose logs --no-log-prefix api | grep redis_unavailable | tail -1
docker compose exec redis redis-cli info persistence | grep -E 'rdb_last_bgsave_status|aof_last_write_status'
```

- `MISCONF`, and one of the two is `err`: Redis could not write to its disk, which is usually full
  (`df -h` on the host). Make room, then save again; writes are taken once it has succeeded:

  ```bash
  docker compose exec redis redis-cli bgsave
  ```

  Until then `worker`, `deliveries` and `scheduler` end with `Unrecoverable error` and are started
  again, over and over: nothing to do about them.

- `OutOfMemoryError`: it is at its `maxmemory`. Pulse's own Redis has none, so this is a Redis of
  yours: give it more, or empty the one that holds the cache.
- `ReadOnlyError`: the address leads to a replica. Point `PULSE_REDIS_URL` and `CELERY_BROKER_URL` at
  the primary.

### How long it lasted

From the api's log:

```bash
docker compose logs --no-log-prefix api | jq -R -c 'fromjson? | select(.message | test("^(redis_(un)?available|with(out)?_redis)")) | [.time, .message]'
```

`redis_unavailable` and `redis_available` are one process's first failure and its first success
after; `without_redis` and `with_redis_again` say which fallback served and how many times. Each
process writes its own, and only when a request needs Redis. `without_redis` with no
`redis_unavailable` before it: Redis is well, and one request asked it for more than fits in half a
second.

## `/ready/pipeline` answers 503

It says only that Pulse is not doing its work. Which part, and why, is in the API's
log: each change of a signal is one WARNING. In the checkout the stack runs from:

```bash
docker compose logs --no-log-prefix api | jq -R -c 'fromjson? | select(.message | startswith("pipeline signal")) | [.time, .message]'
```

prints, for example,
`["2026-12-15T01:20:55.725857+00:00","pipeline signal scheduler is now failed: a monitor due more than 60 s ago in drill-0, drill-1, drill-2, drill-3, drill-4"]`.
Nothing is logged while nobody asks `/ready/pipeline`, and each API process logs its
own changes, so a line can come twice. With `PULSE_METRICS_TOKEN` set, the answer
itself names the signals (README, _Health and readiness_).

Read them in this order: a failure higher up explains the ones below it. Not the
other way: while `scheduler` is failed nothing is queued, so `checking`'s `ok` says
nothing about `worker`. Check `worker` too, or expect `checking` to fail once
`scheduler` is back.

| Failed | First look | What it usually is |
| --- | --- | --- |
| `/ready` too (503) | its `checks` | Postgres or Redis is down: fix that first (_Redis is down_). A signal that could not reach Postgres says `could not be computed (OperationalError)` |
| `redis` | the reason names the broker's Redis (`CELERY_BROKER_URL`) or the cache's (`PULSE_REDIS_URL`); `docker compose ps redis` | Redis stopped, or out of memory. `checking` fails with it (`could not be computed (ConnectionError)`: it reads Redis), and nothing is queued meanwhile, so `scheduler` may follow |
| `scheduler` | `docker compose ps scheduler beat`, then `docker compose logs --no-log-prefix scheduler \| jq -R -c 'fromjson? \| select(.message \| startswith("queued")) \| [.time, .message]'`: a line every 10 s per organization | no line: `scheduler` or `beat` stopped (a healthy `beat` only means its loop runs). Lines, but the reason names one organization: that organization's tick fails, its error is in `scheduler`'s log |
| `checking` | `docker compose ps worker`, then `docker compose exec redis redis-cli -n 0 llen celery` | a growing number: checks are queued and not run, `worker` is stopped or stuck (with `worker` stopped 40 s on a development stack: 100). Near 0 while the reason says no check ended: `worker` takes messages but its processes hang; `docker compose restart worker` |
| `delivering` | the reason. `deliveries overdue and none attempted … in <organizations>`: `docker compose ps deliveries`. `<type>: N attempts … none sent`: `docker compose logs --no-log-prefix deliveries \| jq -R -c 'fromjson? \| select(.message \| test("^delivery_(retry\|send_failed)")) \| [.time, .message, .error]'` | overdue: `deliveries` stopped or stuck. Failing: the error names the cause, `relay_unavailable` or `relay_refused` for the relay (check `PULSE_EMAIL_HOST`, its login and `PULSE_EMAIL_FROM`), `name_not_resolved`, `timeout` or `connection_refused` for Slack or the receivers (DNS or the network from the `deliveries` container) |

`delivering` stays `ok` while the `deliveries` workers die at each attempt and are
replaced: attempts go on starting. The early sign is `delivery_lease_taken_over`
(_Do workers keep dying?_, below).

`checking` stays `ok` while checks end without recording a result (the worker's
database writes fail): monitors then turn `unknown` on the status pages. Look for
errors in `worker`'s log; `docker compose logs worker | grep "was not run"` lists the
checks that waited too long in the queue.

`over budget after N organization(s), M not visited` means one signal did not finish
within `PULSE_DEPENDENCY_TIMEOUT_S`: Postgres is slow, or the installation outgrew the
budget ([ADR 0058](docs/adr/0058-readiness-and-pipeline-health.md), _When to
revisit_). When Postgres cancelled a statement for it, the line before is
`pipeline: the budget ran out in <organization>`, with the cancelled statement's
error.

## A healthy target's checks fail now and then

First see whether the worker itself stood still: a cloud host moved to another machine, a paused container, a host that
swaps or is short of CPU. In the checkout the stack runs from:

```bash
docker compose logs --no-log-prefix worker | jq -R -c 'fromjson? | select(.message | test("stood still")) | [.time, .organization, .message]'
```

prints, for example,
`["2026-12-27T13:00:00.123456+00:00","acme","monitor 7: the worker stood still for 1503 ms during its check (timeout), checking again"]`.

- **Lines at the times of the failures**: the host pauses, or is short of CPU. The end of the line says what Pulse did
  ([ADR 0010](docs/adr/0010-check-deadline.md), amended 2026-12-27):
  - `checking again`: the second result was saved, so the target failed twice, or the worker stood still twice.
  - `no time to check again` (a `timeout_s` of 20 s or more, or a very long pause): the failure may be the pause's.
  - `not checking again: the monitor changed meanwhile`: it was edited or deleted during the check.

  Lines on most days are the host's to solve. Run `vmstat 5` on it: `si` and `so` above 0 mean it swaps; `r` above its
  number of CPUs, that it is short of CPU; `st` above 0, that its provider gives the CPU to others. If all are quiet,
  see the provider's maintenance log.
- **No line, and the checks failed with `timeout` or were slow**: the worker stood still for less than 200 ms, or for
  no more than half of the check, so look at the target and the network first.
- **No line, and another cause** (`error`, `tls`, `dns`): the worker does not say whether it stood still. A target can hang
  up on a worker that stopped for longer than the target waits for a client, so look for lines of other monitors at the
  same time.

## An alert did not reach a destination

First, the destination's `health` (`GET /t/<slug>/destinations/<id>/`, owner or
admin): `failing` with its `reason` says how the last attempt or test failed and
`since` since when; `POST /t/<slug>/destinations/<id>/ping/` sends it a test, whose
result shows as `last_ping` a few seconds later (README, _Alert destinations_). A
`reason` such as `relay_unavailable`, `mail_off` or `rate_limited` is on Pulse's
side, not the receiver's. Then the newest attempt:

Every notification becomes one delivery per destination, and every try of a
delivery is a row ([ADR 0054](docs/adr/0054-delivery-per-destination.md)). Find
where it stopped. An owner or admin of the organization reads the same rows through
the API, without database access: the monitor's alerts, then the delivery log
(README, _The delivery log_). On the host, in the checkout the stack runs from:

```bash
make psql
```

then, in `psql`, for Acme (`slug = 'acme'`; the first line puts the session in
its schema):

```sql
SELECT format('SET search_path TO %I', schema_name) FROM organizations WHERE slug = 'acme' \gexec
SELECT d.id, n.kind, d.destination_id, d.status, d.reason, d.attempts, d.next_attempt_at, d.lease_expires_at, d.last_status_code, d.last_error FROM deliveries d JOIN notifications n ON n.id = d.notification_id ORDER BY d.id DESC LIMIT 20;
SELECT number, started_at, finished_at, outcome, status_code, duration_ms, error, target_shown FROM delivery_attempts WHERE delivery_id = <id> ORDER BY number;
```

The second `SELECT` lists the newest deliveries; the third, every attempt of the
one whose id replaces `<id>`. `\q` leaves. Nothing here changes anything.

From an incident's alerts, in the same session:

```sql
SELECT a.id, a.kind, a.incident_id, a.notification_id, count(d.id) AS deliveries FROM alerts a LEFT JOIN deliveries d ON d.notification_id = a.notification_id GROUP BY a.id ORDER BY a.id DESC LIMIT 10;
```

One line per alert, newest first, with how many deliveries its notification has.
`deliveries` 0 on an `opened`: the organization had no usable destination then,
so nobody was told (README, _Alert destinations_): the line `alert_not_routed`,
below, says so too, and `make without-destination` lists the organizations it would
happen to now. 0 on a `resolved` or `closed`:
no destination was told its opening, as for an incident open across the upgrade
to destinations. `notification_id` empty: an alert of the previous release, which
it sent itself to `PULSE_WEBHOOK_URL`.

| What it shows | What happened | What to do |
| --- | --- | --- |
| `pending`, `attempts` 0, `next_attempt_at` long past | its queue message was lost (the broker was down at the commit, or Redis was emptied) | the sweep queues it within a minute of being 2 minutes overdue (ADR 0062). Still there after 3 minutes: `deliveries` or `beat` is stopped, or the queue is more than a minute deep; look for `deliveries_swept`, below |
| `pending`, `last_error` `rate_limited` | the organization's `deliveries_per_hour` was reached or, for a mailbox, a mail limit (`emails_per_hour`, `PULSE_EMAIL_MAX_PER_MINUTE`) | it is tried when the limit frees a slot, at `next_attempt_at`, past its retry window too. If other deliveries take that slot it waits for the next one, until `PULSE_DELIVERY_MAX_AGE_HOURS`. A mail with many ahead of it looks again every hour |
| `failed`, `rate_limited` | written by an earlier version, which gave up a delivery whose slot fell after its retry window | send it again by hand if it is still worth telling (below) |
| `pending`, attempts with `error` `timeout`, `connection_refused`, `name_not_resolved` or a 5xx | the receiver is down or slow; retried within `PULSE_DELIVERY_RETRY_MINUTES` | the receiver; `next_attempt_at` is the next try |
| `sending`, `lease_expires_at` long past | the worker died during the attempt (killed at the hard limit, out of memory, stopped), or Postgres was unreachable for more than about 7 s when it recorded the result (an error from `send_delivery` in `docker compose logs deliveries`), or it sent nothing because its claim no longer held (`delivery_not_sent_claim_lost`) | the sweep queues it within a minute of `lease_expires_at`, and the claim takes it over (an attempt `lease_lost`, then a new one, past its retry window too; ADR 0054). Still there after 2 minutes: as the row above. `docker compose logs deliveries` around `lease_expires_at` says why it died |
| `pending`, attempts with `error` `send_failed` | the connection to Postgres was lost during the attempt, before the request (`delivery_send_failed: … OperationalError`) | nothing: it is tried again at `next_attempt_at`, past its retry window too. If it repeats, Postgres's log |
| `pending`, `last_error` `lease_lost`, `next_attempt_at` minutes away | two or more workers died sending it: it waits longer after each, up to an hour (`delivery_lease_taken_over: … workers died`) | `docker compose logs deliveries` at each attempt's start says why they died: the hard limit (a receiver that answers a byte at a time), out of memory, a stopped container |
| `failed`, `send_failed`, `last_error` `lease_lost` | 20 workers died sending it, over about 8 hours; the receiver may have had it each time | as the row above; once the cause is gone, send it again by hand (below) |
| `failed`, `send_failed`, any other `last_error` | a fault in Pulse while sending: the `delivery_send_failed` line names the exception's type | the line, then a fix in Pulse; the attempt was not made, or not to the end |
| `failed`, `receiver_refused` or `redirect_refused` | the receiver answered 400, 405, 410, 413, 415 or 422, or a redirect | the receiver's URL or its validation; an attempt's `status_code` says which |
| `failed`, `slack_rejected` | Slack answered 400, 403, 404 or 410: the webhook was removed, revoked or its channel archived; `last_error` holds Slack's word (`no_service`) | make a new incoming webhook in Slack and give the destination its URL |
| `failed`, `email_rejected` | the relay refused the recipient for good; the attempt's `error` holds its code and words | the address, or the relay's rules for it |
| `pending`, attempts with `error` `relay_unavailable`, `relay_refused`, `recipient_refused`, `recipient_unanswered`, `mail_off` or `unreadable_reply` | the relay did not answer, refused Pulse before the recipient (its login or sender), said "not now" to the recipient or did not answer once it had it, mail is off, or its reply had no code; retried within the window | _Mail is not arriving_, above; the `recipient_` ones are about the address or the relay's rules for it |
| `failed`, `receiver_auth_refused` | 401 or 403 until the window ended | the receiver's secret: the destination's signing secret, given once when it was made. One without `=` at its end was made in URL-safe base64, which a Standard Webhooks library misreads: the receiver, after `whsec_`, replaces every `-` by `+` and every `_` by `/`, and adds the `=` ([ADR 0074](docs/adr/0074-standard-webhooks.md)). Then the receiver's clock |
| `failed`, `blocked_address` | the URL's host resolves to a private address now | the receiver's DNS, or `PULSE_ALLOWED_PRIVATE_DESTINATION_HOSTS`; for a host listed there, an address no list opens ([ADR 0071](docs/adr/0071-addresses-no-allow-list-opens.md)) |
| `failed`, `cannot_decrypt` | no configured key opens the destination's secrets (after a restore under another key) | _A secret does not open_, below |
| `failed`, `retry_window_ended` | every attempt failed for `PULSE_DELIVERY_RETRY_MINUTES` | the attempts' `error` and `status_code` |
| `expired`, `not_sent_in_time` | it waited past `PULSE_DELIVERY_MAX_AGE_HOURS` | send it again by hand if it is still worth telling (below) |
| `skipped`, `destination_deleted` or `destination_inactive` | the destination was deleted or switched off before it was sent | restoring or switching it on sends nothing that was skipped |
| `skipped`, `monitor_deleted` | an `opened` not yet tried when its monitor was deleted: nobody was told, so no `closed` follows it | nothing |

Once the cause of a `failed` or `expired` delivery is fixed, an owner or admin sends
it again from the API: `POST /t/<slug>/deliveries/<id>/retry/` (README, _The
delivery log_). It answers `202` and the row is `pending` again; a `409` says why
not in its `code` (`superseded`: the incident's ending already reached that
destination, so the opening is not sent after it). The api container logs
`delivery_retry_requested` with the delivery's id and the membership that asked;
from then on the `deliveries` lines below follow it as any delivery.

**What the `deliveries` container said**, from the host:

```bash
docker compose logs --since 1h deliveries | grep -F '"delivery": <id>,'
```

`docker compose logs --since 1h deliveries` prints the last hour of the
container's JSON lines; `grep -F` keeps those about the delivery whose id replaces
`<id>`. Each line's message starts with its event: `delivery_claimed`,
`delivery_attempt` (with `outcome`, `status_code` and `error`), `delivery_sent`,
`delivery_retry`, `delivery_failed`, `delivery_expired`, `delivery_skipped`,
`delivery_paced`, `delivery_waits_for_order`, `delivery_rate_limited`,
`delivery_claim_busy`, `delivery_not_sent_claim_lost` (right before the request the
lease had passed, the monitor was purged, or the destination was off and is on
again: nothing was sent), `delivery_not_due` (a message run before its time, queued
again for it; `a stray message`: a copy, not queued again),
`delivery_lease_taken_over`, `delivery_late_result_ignored`.
`delivery_publish_failed` (with `not_queued`, how many of the notification's were not
queued) and `notification_created` are in the log of the container that made the
notification. No line holds a URL, a secret or a body.

**Do workers keep dying?** From the host:

```bash
docker compose logs --since 24h deliveries | grep -F delivery_lease_taken_over
```

`docker compose logs --since 24h deliveries` prints the last day of the container that
sends; `grep -F` keeps one WARNING for each attempt whose worker died, from the first
death on, with its `delivery` and `lost`, how many died in its cycle. One delivery again
and again points to its receiver; several point to a release, too little memory or the
host. Do not wait for another sign: `/ready/pipeline` stays green, and `delivery_failed`
comes only at the 20th death, about 8 hours later, when that alert has ended.

**Did an alert reach nobody?** From the host:

```bash
docker compose logs --since 24h worker api deliveries | grep -E 'alert_not_routed|notification_reached_nobody'
```

`docker compose logs --since 24h worker api deliveries` prints the last day of the
containers that open incidents (`worker` from checks, `api` by hand), change
destinations (`api`) and send (`deliveries`); `grep -E` keeps one WARNING per opening
that was tried to no destination, with its organization and a `reason`:

- `alert_not_routed`: no destination was active when it opened
  (`no_active_destination`). It has `alert_id`, `incident_id` and `monitor_id`.
- `notification_reached_nobody`: there was one, and each delivery ended before its
  first attempt: the destination was switched off or deleted meanwhile
  (`destination_inactive`, `destination_deleted`), or it waited too long
  (`not_sent_in_time`). `ordering_key` names the incident (`incident:37`) and
  `group_key` the monitor (`monitor:42`).

A destination made afterwards is told of the next incident, not of this one. An opening
that was tried and failed is not here: its delivery is `failed`, with the line
`delivery_failed`. Nor is one whose monitor was deleted before it was sent. Nor is one
whose worker died after the claim and whose destination was then switched off or
deleted: the claim counts as an attempt, so only `delivery_lease_taken_over` and then
`delivery_skipped` say it, and they cannot tell whether the request left.

**Is the sweep running?** From the host:

```bash
docker compose logs --since 15m deliveries | grep -F 'deliveries_swept'
```

`docker compose logs --since 15m deliveries` prints the container's last 15
minutes; `grep -F` keeps the sweep's lines. Each says, for one organization, how
many deliveries it queued again (`overdue`, `lease_expired`) and how long it took
(`duration_ms`). No line means nothing was lost. An overdue delivery with no line
means the sweep is not running: `beat` or `deliveries` is stopped, or the queue
`deliveries` is more than a minute deep and its sweeps expire unread (ADR 0062).

## A secret does not open

Webhook and Slack destinations keep their URL and secret sealed with
`PULSE_SECRETS_KEY` (docs/CONFIGURATION.md, _The secrets key_). Count the ones the configured keys
do not open, from the host, in the repository's folder:

```bash
make check-secrets
```

It runs `manage.py check_secrets` in a new `api` container with `.env`'s keys and
prints `<organization's public id>: ok <n>, failing <n>` for each organization, a
`failing notifications.Destination <id>` line for each secret that does not open,
and `total: ok <n>, failing <n>`. Reads only.

| What it shows | What happened | What to do |
| --- | --- | --- |
| `failing` above 0 everywhere, after a restore | the dump was sealed with another key | put that key in `.env` as `PULSE_SECRETS_KEY`, or as `PULSE_SECRETS_KEY_PREVIOUS` with the new one current, `make up`, then `make reencrypt-secrets OPERATOR=<your name>` (docs/RESTORE.md, _Before you start_) |
| `failing` above 0 after a key change, every line one of the rows kept with the keys at a restore's B8 exit | expected: no key opens those rows, and the key change's step 4 blanked `PULSE_SECRETS_KEY_PREVIOUS` by B3's test (docs/RESTORE.md, B8, _When `remaining` never reaches 0_) | nothing; don't set the replaced key again, it opens none of them (after a leak it would reopen what it seals). They stay counted until the purge reaches destinations (ADR 0059, part 2) |
| `failing` above 0 after a key change, on a row not kept at a B8 exit | `PULSE_SECRETS_KEY_PREVIOUS` was blanked before `make reencrypt-secrets` reported `remaining under another key: 0` | set the old key as `PULSE_SECRETS_KEY_PREVIOUS` again, `make up`, `make reencrypt-secrets OPERATOR=<your name>` |
| `failing` on a few rows, and no copy of their key exists | those secrets are lost | enter those destinations again; a webhook's receiver gets its new secret |
| `public: failing accounts.MfaFactor <id>` after `make restore-tenant` | an account the restore brought back came with its second factor, sealed with the key of the dump's time (docs/adr/0029-backups.md, amended 2026-12-15) | docs/RESTORE.md, B8: that key (the plan's key id names it; with two ids, each in turn) as `PULSE_SECRETS_KEY_PREVIOUS`, `make up`, then `make reencrypt-secrets OPERATOR=<your name>`; with no copy of it, the person's recovery codes still log in, and once acksession has checked it is them, `make mfa-reset EMAIL=<their email> OPERATOR=<your name>` |
| api, worker, deliveries, scheduler and beat stop at start with `pulse.E026` or `pulse.E027` | a key in `.env` is not a Fernet key exactly as base64 writes it (cut short, quoted, or with a space, a dot or a line break in it or around it) | the 44 characters as generated, unquoted, nothing else on the line |
| api, worker, deliveries, scheduler and beat stop at start with `pulse.E033` | `.env.example`'s development key (or another published placeholder) with `DJANGO_DEBUG` off | generate a key of your own (docs/CONFIGURATION.md, _The secrets key_) |

`make reencrypt-secrets` names each row no key opens in an ERROR line of its output
(`no configured key opens notifications.Destination <id> in organization <public
id>`) and fails; the other rows are moved all the same. After a restore of one
organization (docs/RESTORE.md, B8), each line names a row the restore brought back
under a key `.env` does not hold: `accounts.MfaFactor <id> in organization public`
is a restored account's second factor, and `notifications.Destination <id> in
organization <public id>` a destination of the restored organization. Both come
from the dump, so they usually share the dump's key: set it as
`PULSE_SECRETS_KEY_PREVIOUS` (B8, steps 1 to 3). A dump made during a key change
can hold the restored organization's destinations under the other key of that
time, which the plan does not name: B8's query (_When `remaining` never reaches
0_) names it, and B8's steps 1 to 3 with it move them; with no copy of it, they
are handled as any destination whose key is lost. With no copy of a key: a Slack
destination is given its URL again (`PATCH`), which seals it with the current key;
a webhook, which keeps its secret, is deleted and created again; a factor's owner
logs in with a recovery code until, once acksession has checked it is them,
`make mfa-reset` deletes the factor. Then `make reencrypt-secrets` again: B8 blanks
`PULSE_SECRETS_KEY_PREVIOUS` only once it prints `remaining under another key: 0`.

Rows stay counted for good only for a destination of the restored organization
that is deleted and whose key nobody kept: one already deleted in the dump, or a
webhook deleted and created again because its key was lost. Nothing removes a
deleted destination until the purge reaches destinations (ADR 0059, part 2), a
known limit (ADR 0056). B8's _When `remaining` never reaches 0_ says when B is
done then and what that costs: `PULSE_SECRETS_KEY_PREVIOUS` stays set,
`make restore-check` of every later dump fails on those rows, and a later key
change's step 4 goes by B3's test instead of waiting for 0.

## An owner or admin gets 403 mfa_required

Inside an organization, an owner or admin acts only from a session that proved
their second factor ([ADR 0056](docs/adr/0056-mfa.md)). Two 403s say which step is
missing, and only for someone whose role allows the action (a member gets
`role_not_allowed`, as before; an admin inviting an admin, or revoking or resending
an admin's invite, too, since the role is decided from the body or the invite
before the factor is asked):

| Answer | What happened | What they do |
| --- | --- | --- |
| `mfa_enrollment_required` | the account has no confirmed second factor, or only one still waiting for its first code | `POST /me/mfa`, then `POST /me/mfa/confirm` with the app's code; that token then acts |
| `mfa_required` | the account has one, and this session has not proven it: logged in before setting it up, before the deploy, or with a factor set up again since | `POST /reauth` with the password and a code, then the action again with the new token |

**Where each of their sessions stands.** `make psql`, then, with their email:

```sql
SELECT s.id, s.created_at, s.mfa_at, f.confirmed_at, CASE WHEN f.confirmed_at IS NULL THEN 'no factor: mfa_enrollment_required' WHEN s.mfa_at >= f.confirmed_at THEN 'proven' ELSE 'not proven: mfa_required' END AS state FROM sessions s JOIN users u ON u.id = s.user_id LEFT JOIN mfa_factors f ON f.user_id = u.id AND f.confirmed_at IS NOT NULL WHERE u.email = 'admin@acme.test' AND s.revoked_at IS NULL AND s.expires_at > now() ORDER BY s.created_at DESC;
```

`id` is the `sid` claim of the session's access tokens. A session is proven when
its `mfa_at` (the last code proven in it) is at or after the factor's
`confirmed_at`: a factor set up again after the proof is a new factor. `\q` leaves
`psql`. Someone who lost both the phone and the recovery codes cannot prove one
and cannot remove it: that is the operator's reset.

An API key is never asked for a factor: a script with an admin key keeps working.

## Backups unhealthy: the off-site copy

`docker compose ps` shows `backup` as `unhealthy` and the dumps are fine. The
health check names the dumps on its first line and the off-site copy on its second
(README, _The off-site copy_; [ADR 0052](docs/adr/0052-offsite-backups.md)). On
the host, in the repository's folder:

```bash
docker compose exec backup python3 backup.py health
```

`docker compose exec` reaches the running `backup` container; on a host running a
release, type `deploy/release compose` in place of `docker compose`: the release's
files on the digests it verified (docs/DEPLOY.md).

| Its second line | What happened | What to do |
| --- | --- | --- |
| `off-site settings refused: <variable> ...` (unhealthy) | a setting in `.env.backup` cannot work: an unknown name, a missing password or key, a kind Pulse refuses, a number out of range, or one of Pulse's keys (`.env.backup` made from `.env`: make it again from `.env.backup.example`). Only the off-site copy stops; dumps and restores go on | the variable it names, in `.env.backup` (`.env.backup.example`, docs/CONFIGURATION.md), then `make up` |
| `off-site fetch only: PULSE_BACKUP_OFFSITE_FETCH_ONLY is true, ...` (healthy) | a machine set up to rehearse a restore: nothing is copied | on a production host, remove `PULSE_BACKUP_OFFSITE_FETCH_ONLY` from `.env.backup`, then `make up` |
| `off-site copy off: PULSE_BACKUP_OFFSITE_REPOSITORY is not set` | no `.env.backup`, or its address is blank: nothing leaves the server (healthy) | README, _The off-site copy_, to set it up |
| `off-site copies failing since <time>: no repository at the configured address: make backup-offsite-init` | the address names no repository | the address in `.env.backup`; `make backup-offsite-init` only for a new, empty one. The failure then clears at the next try, within 15 minutes, or at once with `make down` and `make up` (`make up` alone does not restart `backup` when its settings did not change) |
| `off-site copies failing since <time>: wrong repository password` | `PULSE_BACKUP_OFFSITE_PASSWORD` is not this repository's | the password from the secret store. Never make a new repository to get past it: the old copies stay readable only with their password |
| `off-site copies failing since <time>: the repository is locked by another restic` | a check or prune held the repository longer than 5 minutes, or a killed restic left a lock | restic never steps over a lock, however old: each copy first removes the locks restic counts stale (older than 30 minutes, or of a restic that is gone from the same container), so a killed restic's lock goes within 30 minutes and the next try after that passes. `make backup-offsite-unlock` below does the same at once. A lock that is not stale belongs to a restic still running somewhere: find it before anything else |
| `off-site copies failing since <time>:` then `Access Denied`, `403`, `401`, `SignatureDoesNotMatch` or `Permission denied (publickey)` | the storage refused the login | the storage's `PULSE_BACKUP_OFFSITE_*` credentials in `.env.backup` and their rights there (README, _The off-site copy_) |
| `off-site copies failing since <time>:` then `unable to start the sftp session` and, at the end, ssh's reason: `(Host key verification failed.)` | the server's host key is not the one in `PULSE_BACKUP_OFFSITE_SSH_KNOWN_HOSTS` (ssh refuses a server it does not know) | compare that line with the server's own key (`ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` on that server); a changed key may be another machine answering in its place |
| `off-site copies failing since <time>:` then `no such host`, `connection refused`, `i/o timeout` or `x509:` | the storage cannot be reached, or its certificate is wrong; restic tried for 15 minutes first (restic 0.20 cannot be told to stop sooner), so health turned unhealthy about 18 minutes after the storage went away | the address's host name, the host's way out (firewall, DNS), the provider's status page |
| `off-site copies failing since <time>: repository contains errors` | `restic check` found damage: the newest copy is not counted | `make backup-offsite-check` below says which files; restic's `repair index` and `repair snapshots` are its tools, run the same way after reading restic's docs on them |
| `off-site copies failing since <time>: restic exited -9` | the kernel killed restic: on a release host, most likely at `backup`'s memory limit (`PULSE_BACKUP_MEMORY`, 128 MiB), which a large repository's index can pass | raise `PULSE_BACKUP_MEMORY` in `.env`, then `make up`; the lock it left goes once stale (30 minutes) |
| `off-site copies failing since <time>: timed out after 1800 s` | one restic call ran 30 minutes | a slow link, or a dump too big for it: `duration_s` on the `offsite ... uploaded` lines |
| `off-site copies failing since <time>: an error in backup.py: make logs SERVICE=backup` | a bug in `backup.py` | the `offsite copy failed:` line in the log has the exception |
| `off-site: no checked copy for more than <h> h; the newest is <name>` | no copy failed, but none finished: uploads are stopped at each dump's slot because they take longer than the interval | a longer `PULSE_BACKUP_INTERVAL_HOURS`, a faster link, or ADR 0052's _When to revisit_ |
| `off-site pruning failing since <time>: <reason>` (healthy) | the daily prune failed: copies are fresh, the storage grows | the reason as above; under a rest-server with `--append-only`, set `PULSE_BACKUP_OFFSITE_KEEP_DAYS=0` |

An address with a login, `rest:https://user:password@…`, is printed as
`rest:https://***@…`: Pulse never shows the password, the storage's keys or the
address's login.

**What the copies did**, in the `backup` log:

```bash
docker compose logs --no-log-prefix backup | jq -R -c 'fromjson? | select(.message | startswith("offsite"))'
```

`offsite <name> uploaded` has `bytes` and `duration_s`; `offsite copy failed:`
has the reason, the dump (`file`) and the newest checked copy (`last_good`);
`offsite copy stopped at <time>: it goes on after the next dump` is a copy cut
short so that the dump comes first; `offsite pruned:` has the count forgotten.
`.offsite` in the volume holds the same state: `docker compose exec backup cat
/backups/.offsite`.

**restic by hand.** Two make targets run restic in a new `backup` container, with
the same settings from `.env.backup` as the service, without the database. On the
host, in the repository's folder (they use the release's files when
`PULSE_VERSION` is set, as every target does).

Remove the locks restic counts stale (older than 30 minutes, or of a restic gone
from the same container: each `make` target runs in a new one, so a lock one of
them left counts stale only after 30 minutes); nothing else changes:

```bash
make backup-offsite-unlock
```

Read the repository's structure and name what is damaged. It changes no copy,
but it takes the repository's exclusive lock while it runs: it needs a login that
may write lock files (not a read-only key, and refused on a fetch-only machine),
and the service's copies wait for it, failing after 5 minutes:

```bash
make backup-offsite-check
```

Anything else restic can do (its `repair` commands, `forget` by hand) is run
after reading restic's documentation on it, from a shell in a new `backup`
container (`deploy/release compose run --rm --no-deps backup sh` on a host running a
release, `docker compose run --rm --no-deps backup sh` in development), with restic's own
variables set from the `PULSE_BACKUP_OFFSITE_*` ones by hand.

**A failure clears itself** once a copy and its check pass: the service tries every
15 minutes, and at once when it starts (healthy while it tries). `make backup`
makes a dump and copies it now, and says which of the two failed.
