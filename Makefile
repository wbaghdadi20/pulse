# Shortcuts for the commands typed most. `make` alone lists them.
#
# Each target prints the commands it runs, and every one of them can be typed by
# hand instead: README.md and LOADTEST.md say what each part means. A value is
# given as NAME=value after the target: make logs SERVICE=worker

# The demo profile's services (catcher, flaky, mailpit), whatever an older .env says.
DEV      := docker compose --profile demo
SHOP     := docker compose -f shop/compose.yaml
# Naming the files leaves compose.override.yaml out: api is then the runtime image
# under gunicorn, on its own database.
LOADTEST := docker compose -f compose.yaml -f loadtest/compose.loadtest.yaml
LOCUST   := loadtest/.venv/bin/locust
# PULSE_VERSION, exported or in .env, selects the release's files (docs/DEPLOY.md, _Running one_).
# deploy/release runs them only on the digests the release published, verifying first.
ifndef PULSE_VERSION
PULSE_VERSION := $(shell sed -n -E 's/^[[:space:]]*(export[[:space:]]+)?PULSE_VERSION[[:space:]]*=[[:space:]]*//p' .env 2>/dev/null | tail -n 1 | tr -d "\"'")
endif
ifdef PULSE_VERSION
STACK    := deploy/release compose
SHOP     := :
# Compose leaves a profile's containers running on a down without it: catcher and
# flaky of a host that ran a release from before they moved into the demo profile.
DOWN     := $(STACK) --profile demo down
else
STACK    := $(DEV)
DOWN     := $(DEV) down
endif
# For a command the operator log records: who ran it on the host, and the name given
# with OPERATOR=. In the environment, which a release from before the log ignores.
OPERATOR_ENV = --env PULSE_RAN_BY="$$(id -un)" $(if $(OPERATOR),--env PULSE_OPERATOR=$(call quote,$(OPERATOR)))
# A new container of the backup service for one command: it alone mounts the dumps'
# volume. Compose starts Postgres first if it is not running.
BACKUP   := $(STACK) run --rm backup python3 backup.py
# The same, naming who ran it in the operator log.
BACKUP_BY = $(STACK) run --rm $(OPERATOR_ENV) backup python3 backup.py

SERVICE  ?= api
DB       ?=
ARGS     ?=
TAG      ?=
WORKERS  ?= 4
USERS    ?= 50
RATE     ?= 5
DURATION ?= 2m
FILE     ?=
# The organization a restore brings back, by its public id. CONFIRM=yes makes a
# change a target only describes without it.
ORG_ID   ?=
CONFIRM  ?=
DIR      ?=
MONITOR  ?= 1
DAYS     ?= 30
# The organization `status`, `explain` and the demo targets look at, by its slug.
ORG      ?= acme
# The two commits loadtest-compare measures, its runs per side and its warm-up per run.
BASE     ?= main
HEAD     ?= HEAD
RUNS     ?= 5
WARMUP   ?= 30s
# loadtest-fairness: the processes of `worker`; several with commas.
PROCESSES ?= 8
# Each run first waits until the 1-minute load average has stayed under this for
# two minutes.
QUIET    ?= 3.5
# Worked out once per make, so HEAD moving during a comparison does not change it.
ifndef RESULTS
RESULTS  := loadtest/results/$(shell git rev-parse --short=7 '$(BASE)^{commit}')-$(shell git rev-parse --short=7 '$(HEAD)^{commit}').json
endif
COMPARE  := python3 loadtest/compare.py

# migrate and the seed run in whichever api container is up. If that is the
# development one they would land in the development database, so the load-test
# targets refuse unless api is the load-test one.
define require_loadtest_api
@test "$$($(DEV) exec -T api printenv POSTGRES_DB 2>/dev/null)" = pulse_loadtest \
	|| { echo "api is not running as it is load-tested. First: make loadtest-up"; exit 1; }
endef

# A value as one shell word: quotes and spaces in it reach the command as typed.
quote = '$(subst ','\'',$(1))'

# $(abspath) and $(dir) split a path at its spaces.
define no_spaces
$(if $(word 2,x$($(1))x),$(error $(1)= has a space: name a path without one))
endef

define require_file
@test -n $(call quote,$(FILE)) || { echo "FILE=<dump> is needed: make backups lists them"; exit 1; }
endef

define require_org_id
@test -n $(call quote,$(ORG_ID)) || { echo "ORG_ID=<public id> is needed: the organization_id of API answers, payloads and logs"; exit 1; }
endef

# CONFIRM=yes counts only when typed on the command line: an exported CONFIRM would
# turn every plan into a change.
define confirmed
@test "$(origin CONFIRM)" != environment || { echo "CONFIRM is set in the environment: unset it, and type CONFIRM=yes on the command line"; exit 1; }
@case $(call quote,$(CONFIRM)) in ''|yes) ;; *) echo "CONFIRM=yes makes the change, and nothing else does"; exit 1;; esac
endef

# EMAIL and OPERATOR count only when typed on the command line: a shell's EMAIL would
# name another account.
define typed_here
@test "$(origin $(1))" = "command line" || { echo "Type $(1)=<...> on the command line: one from the environment or .env does not count"; exit 1; }
endef

define development_only
@test -z "$(PULSE_VERSION)" || { echo "make $@ is for development only: it runs api built from the checkout, and a release host runs only the release's verified images"; exit 1; }
endef

define pulse_stopped
@test -z "$$($(STACK) ps --quiet api worker deliveries scheduler beat)" || { echo "api, worker, deliveries, scheduler or beat is running: make down first"; exit 1; }
endef

.DEFAULT_GOAL := help
.PHONY: help up down verify-release deploy-check deployed migrate preflight releases migrate-orgs-back seed test openapi release-check end-sessions reencrypt-secrets check-secrets operator-log create-organization resend-owner-invite drop-unclaimed-organization recovery-proof recovery-proof-end mfa-reset deactivate-user send-test-email logs psql explain status rollup purge purge-dry-run restore-organization hold-slug slug-holds without-destination \
	backup backups backup-export backup-import \
	backup-offsite-init backups-offsite backup-offsite-fetch backup-offsite-check backup-offsite-unlock \
	restore-check restore restore-undo restore-done \
	restore-tenant restore-tenant-undo restore-clear-redis \
	demo-ready demo-watch demo-break demo-fix demo-alerts \
	loadtest-up loadtest-seed loadtest loadtest-down \
	loadtest-compare loadtest-compare-prepare loadtest-compare-run \
	loadtest-compare-continue loadtest-compare-report loadtest-compare-down \
	loadtest-fairness loadtest-fairness-down

help: ## List the targets
	@awk -F ':.*## ' '/^[a-z-]+:.*## / {printf "  make %-26s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

up: ## Start Pulse and shop for development (also the way back from a load test); with PULSE_VERSION set, the release, without shop
	@test -f .env || { echo "No .env yet: README, Quick start, steps 2 and 3"; exit 1; }
	docker network inspect pulse-targets > /dev/null 2>&1 || docker network create pulse-targets
	$(STACK) run --build --rm api python manage.py migrate_all
	$(STACK) up -d --build --wait --wait-timeout 180
	$(SHOP) up -d --build --wait

down: ## Stop Pulse and shop (database data is kept)
	$(SHOP) down
	$(DOWN)

migrate: ## Apply migrations to public, the template schema and every organization
	$(STACK) exec api python manage.py migrate_all

verify-release: ## Before an upgrade or a rollback: check the release's images against the digests it published and record them; starts nothing
	@test -n "$(PULSE_VERSION)" || { echo "Set PULSE_VERSION in .env to the release to run: docs/DEPLOY.md, Running one"; exit 1; }
	deploy/release verify

deploy-check: ## On a production host, after editing .env and before make up: the mode of .env and .env.backup, then Django's deployment checklist
	@test -f .env || { echo "No .env yet: docs/DEPLOY.md, First deployment, steps 2 and 3"; exit 1; }
	@for file in .env .env.backup; do \
		test -f $$file || continue; \
		mode=$$(stat -c %a $$file); case $$mode in *00) ;; *) echo "$$file has mode $$mode, so other accounts can read or change it: chmod 600 $$file"; exit 1 ;; esac; \
	done
	$(STACK) run --build --rm --no-deps api python manage.py check --deploy --fail-level WARNING

deployed: ## The image each Pulse service runs and its registry digest, to compare with the release notes; changes nothing
	@for service in api worker deliveries scheduler beat backup; do \
		container=$$($(STACK) ps --quiet $$service); \
		if [ -z "$$container" ]; then echo "$$service: not running"; continue; fi; \
		image=$$(docker inspect --format '{{.Config.Image}}' $$container); \
		digests=$$(docker image inspect --format '{{join .RepoDigests " "}}' $$(docker inspect --format '{{.Image}}' $$container)); \
		echo "$$service: $$image $${digests:-(built on this host, no registry digest)}"; \
	done

preflight: ## Before starting new code: list every monitor of every organization its migrations would refuse; migrates nothing
	$(STACK) run --build --rm api python manage.py migrate_all --preflight

releases: ## The release that last migrated each schema, and each one not at the release that runs; changes nothing
	$(STACK) run --build --rm api python manage.py schema_releases

migrate-orgs-back: ## Development only, with every process stopped: undo every orgs migration after TO, and the data each one holds: make migrate-orgs-back TO=<migration>. Undo: make up
	@test -z "$(PULSE_VERSION)" || { echo "make migrate-orgs-back is for development only: a release goes back by restoring a backup (docs/RESTORE.md)"; exit 1; }
	@test -n "$(TO)" || { echo "Name the migration to go back to: make migrate-orgs-back TO=<migration>"; exit 1; }
	$(DEV) run --build --rm api python manage.py migrate orgs $(TO)

seed: ## Create the development organizations acme and globex, and shop's monitors in acme
	$(DEV) exec api python manage.py seed_demo

test: ## Run the tests. One file: make test ARGS=tests/monitors/test_retention.py
	$(DEV) exec api pytest -q -n auto $(ARGS)

openapi: ## Write docs/openapi.yaml from the code, after changing an endpoint. CI fails when it is stale
	$(DEV) exec api python manage.py spectacular --file docs/openapi.yaml --validate --fail-on-warn

release-check: ## Before tagging: is TAG the API version in docs/openapi.yaml? make release-check TAG=v0.2.0
	@test -n "$(TAG)" || { echo "Name the tag: make release-check TAG=v0.2.0"; exit 1; }
	$(DEV) exec api python .github/release_version.py $(TAG)

end-sessions: ## End every session, everyone logs in again: after changing a leaked PULSE_JWT_SECRET, or a theft. OPERATOR=<your name> names you in the operator log
	$(STACK) exec $(OPERATOR_ENV) api python manage.py end_sessions

reencrypt-secrets: ## After changing PULSE_SECRETS_KEY (the old one in PULSE_SECRETS_KEY_PREVIOUS): seal every secret again with the new key. OPERATOR=<your name> names you in the operator log
	$(STACK) run --rm $(OPERATOR_ENV) api python manage.py reencrypt_secrets

check-secrets: ## Open every secret kept with the configured keys and count those that do not open, read-only
	$(STACK) run --rm api python manage.py check_secrets

operator-log: ## What operators did, oldest first, read-only: make operator-log [ORG=<slug>] [SINCE=<YYYY-MM-DD>]
	$(STACK) exec api python manage.py operator_log $(if $(ORG),--org $(call quote,$(ORG))) $(if $(SINCE),--since $(call quote,$(SINCE)))

recovery-proof: ## For someone kept out by wrong passwords on their email, once verified: make recovery-proof EMAIL=<email> OPERATOR=<your name>. Undo: make recovery-proof-end
	$(call typed_here,EMAIL)
	$(call typed_here,OPERATOR)
	$(STACK) exec api python manage.py issue_recovery_proof $(call quote,$(EMAIL)) --operator $(call quote,$(OPERATOR)) --ran-by "$$(id -un)"

recovery-proof-end: ## End an account's live recovery proof: make recovery-proof-end EMAIL=<email> OPERATOR=<your name>
	$(call typed_here,EMAIL)
	$(call typed_here,OPERATOR)
	$(STACK) exec api python manage.py issue_recovery_proof $(call quote,$(EMAIL)) --operator $(call quote,$(OPERATOR)) --ran-by "$$(id -un)" --end

mfa-reset: ## For someone who lost their second factor, once acksession has checked it is them: make mfa-reset EMAIL=<email> OPERATOR=<your name>. No undo: they set up a new one
	$(call typed_here,EMAIL)
	$(call typed_here,OPERATOR)
	$(STACK) exec api python manage.py reset_mfa $(call quote,$(EMAIL)) --operator $(call quote,$(OPERATOR)) --ran-by "$$(id -un)"

deactivate-user: ## Close a person's account and end their memberships, once acksession has checked the request: make deactivate-user EMAIL=<email> OPERATOR=<your name>. Refused while they own an organization that is not deleted. No undo
	$(call typed_here,EMAIL)
	$(call typed_here,OPERATOR)
	$(STACK) exec api python manage.py deactivate_user $(call quote,$(EMAIL)) --operator $(call quote,$(OPERATOR)) --ran-by "$$(id -un)"

create-organization: ## A customer organization with no member, and its owner's invitation token, shown once: make create-organization SLUG=<slug> NAME=<name> OWNER=<email> OPERATOR=<your name>. Undo: make drop-unclaimed-organization SLUG=<slug> CONFIRM=yes
	$(call typed_here,SLUG)
	$(call typed_here,NAME)
	$(call typed_here,OWNER)
	$(STACK) exec $(OPERATOR_ENV) api python manage.py create_organization $(call quote,$(SLUG)) --name $(call quote,$(NAME)) --owner $(call quote,$(OWNER))

resend-owner-invite: ## A new owner invitation for an organization nobody joined yet, the last one stops working: make resend-owner-invite SLUG=<slug> OPERATOR=<your name>. No undo needed
	$(call typed_here,SLUG)
	$(STACK) exec $(OPERATOR_ENV) api python manage.py resend_owner_invite $(call quote,$(SLUG))

drop-unclaimed-organization: ## What dropping an organization nobody ever joined removes: make drop-unclaimed-organization SLUG=<slug>; CONFIRM=yes drops it, OPERATOR=<your name> names you. Undo: make create-organization again
	$(call typed_here,SLUG)
	$(confirmed)
	$(STACK) exec $(OPERATOR_ENV) api python manage.py drop_unclaimed_organization $(call quote,$(SLUG)) $(if $(filter yes,$(CONFIRM)),--confirm)

send-test-email: ## Send one test message through the relay PULSE_EMAIL_* name, now, and print its answer: make send-test-email TO=<address>
	$(call typed_here,TO)
	$(STACK) exec api python manage.py send_test_email --to $(call quote,$(TO))

logs: ## Follow one service's log: make logs SERVICE=worker
	$(STACK) logs -f $(SERVICE)

psql: ## Open psql on Pulse's database, or another: make psql DB=pulse_loadtest
	$(DEV) exec postgres sh -c 'psql -U "$$POSTGRES_USER" -d "$(if $(DB),$(DB),$$POSTGRES_DB)"'

explain: ## How Postgres runs the uptime query over raw checks in an organization: make explain ORG=acme MONITOR=1 DAYS=7
	$(DEV) exec postgres sh -c 'psql -U "$$POSTGRES_USER" -d "$(if $(DB),$(DB),$$POSTGRES_DB)" -v ON_ERROR_STOP=1 -c "SELECT set_config('"'"'search_path'"'"', schema_name, false) AS search_path FROM organizations WHERE slug = '"'"'$(ORG)'"'"'" -c "EXPLAIN (ANALYZE, BUFFERS) SELECT monitor_id, count(*), count(outcome) FILTER (WHERE outcome = '"'"'down'"'"'), count(outcome) FILTER (WHERE during_maintenance), count(outcome) FILTER (WHERE during_maintenance AND outcome = '"'"'down'"'"'), percentile_disc(0.95) WITHIN GROUP (ORDER BY latency_ms) FROM checks WHERE monitor_id = $(MONITOR) AND checked_at > now() - make_interval(days => $(DAYS)) GROUP BY monitor_id"'

status: ## Print the state of each monitor on an organization's status page: make status ORG=acme
	@curl -s localhost:8100/t/$(ORG)/status | python3 -c 'import json, sys; [print(m["state"], m["name"], sep="\t") for m in json.load(sys.stdin)["monitors"]]'

rollup: ## Run the hourly roll-up of checks now
	$(DEV) exec worker celery -A config call monitors.tasks.roll_up_checks

purge: ## Purge now what was deleted and is past its purge_after, and release the slugs whose hold is over, as the daily job does, and print the summary. No undo: restore from a backup
	$(STACK) exec worker python manage.py purge

purge-dry-run: ## What the purge would do now, one line per object and per slug due for release; reads only, takes no lock
	$(STACK) exec worker python manage.py purge_dry_run

restore-organization: ## A deleted organization back, once acksession has checked the request: make restore-organization ORG_ID=<public id> REASON="<why>" prints the plan and its deleted_at; add DELETED_AT=<that time> CONFIRM=yes to restore it, OPERATOR=<your name> names you. No undo by an operator: only its owner can delete it again
	$(require_org_id)
	$(call typed_here,REASON)
	$(confirmed)
	$(if $(filter yes,$(CONFIRM)),$(call typed_here,DELETED_AT))
	$(STACK) exec $(OPERATOR_ENV) api python manage.py restore_organization $(call quote,$(ORG_ID)) --reason $(call quote,$(REASON)) $(if $(OPERATION_ID),--operation-id $(call quote,$(OPERATION_ID))) $(if $(filter yes,$(CONFIRM)),--confirm --deleted-at $(call quote,$(DELETED_AT)))

hold-slug: ## Hold an organization's slug for ever, whatever its state, so that no one else gets it after its purge: make hold-slug SLUG=<slug> REASON="<why>" OPERATOR=<your name>. No undo: lifting a hold is not built
	$(call typed_here,SLUG)
	$(call typed_here,REASON)
	$(STACK) exec $(OPERATOR_ENV) api python manage.py hold_slug $(call quote,$(SLUG)) --reason $(call quote,$(REASON))

slug-holds: ## Every slug held and not released, with its organization's state and until when; reads only
	$(STACK) exec api python manage.py slug_holds

without-destination: ## The organizations with no active destination, whose alerts reach nobody; reads only
	$(STACK) exec api python manage.py without_destination

backup: ## One dump of the whole database now, into the backups volume
	$(BACKUP) dump

backups: ## The dumps, oldest first, with their time and size
	$(BACKUP) list

# As root inside the container, which can read the dumps' volume and give each copy
# the owner of the folder it lands in.
backup-export: ## Copy the dumps a folder of this machine lacks into it, for the copy kept elsewhere: make backup-export DIR=<folder>
	$(call no_spaces,DIR)
	@test -d $(call quote,$(DIR)) || { echo "DIR=<an existing folder> is needed"; exit 1; }
	$(STACK) run --rm --no-deps --user root --volume $(call quote,$(abspath $(DIR)):/export) backup python3 backup.py export /export

backup-import: ## Copy one dump from elsewhere into the backups volume: make backup-import FILE=<path of a .dump>
	$(call no_spaces,FILE)
	@test -f $(call quote,$(FILE)) || { echo "FILE=<path of a .dump on this machine> is needed"; exit 1; }
	$(STACK) run --rm --no-deps --user root --volume $(call quote,$(abspath $(dir $(FILE))):/import:ro) backup python3 backup.py import $(call quote,/import/$(notdir $(FILE)))

# The off-site repository needs no database: --no-deps, so these work on a fresh host
# before Postgres is up (docs/RESTORE.md, After a lost host).
backup-offsite-init: ## Make the off-site repository set in .env.backup, once (docs/adr/0052-offsite-backups.md)
	$(STACK) run --rm --no-deps backup python3 backup.py offsite-init

backups-offsite: ## The dumps off-site, oldest first, with their time and size
	$(STACK) run --rm --no-deps backup python3 backup.py offsite-list

backup-offsite-fetch: ## Bring one dump back from off-site into the backups volume: make backup-offsite-fetch FILE=<dump|latest>
	$(call no_spaces,FILE)
	@test -n $(call quote,$(FILE)) || { echo "FILE=<dump|latest> is needed: make backups-offsite lists them"; exit 1; }
	$(STACK) run --rm --no-deps backup python3 backup.py offsite-fetch $(call quote,$(FILE))

backup-offsite-check: ## Check the off-site repository's structure, as each copy does (DEBUGGING.md)
	$(STACK) run --rm --no-deps backup python3 backup.py offsite-check

backup-offsite-unlock: ## Remove the off-site locks a stopped restic left (DEBUGGING.md)
	$(STACK) run --rm --no-deps backup python3 backup.py offsite-unlock

restore-check: ## Restore a dump into a new database, compare its rows with Pulse's, open its secrets with Pulse's key, drop it: make restore-check FILE=<dump>
	$(require_file)
	$(BACKUP) check $(call quote,$(FILE)) --keep
	status=0; $(STACK) run --rm api sh -c 'POSTGRES_DB="$${POSTGRES_DB}_restore_check" exec python manage.py check_secrets' || status=$$?; $(BACKUP) drop-check; exit $$status

restore: ## Pulse stopped (make down): its database kept aside, the dump restored in its place: make restore FILE=<dump>. Undo: make restore-undo
	$(require_file)
	$(pulse_stopped)
	$(BACKUP) restore $(call quote,$(FILE))

restore-undo: ## Pulse stopped: what going back to the database from before make restore drops; CONFIRM=yes does it
	$(confirmed)
	$(pulse_stopped)
	$(BACKUP) restore-undo $(if $(filter yes,$(CONFIRM)),--confirm)

restore-done: ## What dropping the database from before make restore means; CONFIRM=yes drops it, for good
	$(confirmed)
	$(BACKUP) restore-done $(if $(filter yes,$(CONFIRM)),--confirm)

restore-clear-redis: ## After make restore, before make up: stop api, worker, deliveries, scheduler and beat, and empty the task queue, the cache and the locks in Redis
	$(STACK) stop api worker deliveries scheduler beat
	$(STACK) run --rm api python manage.py flush_redis

restore-tenant: ## The plan for restoring one organization into the running database: make restore-tenant FILE=<dump> ORG_ID=<public id>; CONFIRM=yes applies it, OPERATOR=<your name> names you in the operator log
	$(require_file)
	$(require_org_id)
	$(confirmed)
	$(BACKUP_BY) restore-tenant $(call quote,$(FILE)) $(call quote,$(ORG_ID)) $(if $(filter yes,$(CONFIRM)),--confirm)

restore-tenant-undo: ## What undoing an organization's restore drops: make restore-tenant-undo ORG_ID=<public id>; CONFIRM=yes does it, OPERATOR=<your name> names you in the operator log
	$(require_org_id)
	$(confirmed)
	$(BACKUP_BY) restore-tenant-undo $(call quote,$(ORG_ID)) $(if $(filter yes,$(CONFIRM)),--confirm)

demo-ready: ## Before the demo: is everything it needs running? Each line says ok, or what to run
	@curl -fs -o /dev/null localhost:8100/ready \
		&& echo "ok    Pulse answers" || echo "FAIL  Pulse does not answer.        Run: make up"
	@test "$$($(DEV) exec -T api printenv POSTGRES_DB 2>/dev/null)" != pulse_loadtest \
		&& echo "ok    api is the development one" || echo "FAIL  api is in load-test mode.       Run: make loadtest-down"
	@test "$$($(DEV) ps --status running --services 2>/dev/null | grep -cE '^(worker|deliveries|scheduler|beat)$$')" = 4 \
		&& echo "ok    worker, deliveries, scheduler and beat are running" || echo "FAIL  worker, deliveries, scheduler or beat is stopped. Run: make up"
	@test "$$($(SHOP) ps --status running --services 2>/dev/null | grep -c .)" = 3 \
		&& echo "ok    shop, shop-db and shop-redis are running" || echo "FAIL  part of shop is stopped.        Run: make demo-fix, or make up"
	@curl -fs -o /dev/null localhost:8400/ \
		&& echo "ok    catcher answers" || echo "FAIL  catcher does not answer.      Run: make up"
	@curl -fs -o /dev/null localhost:8025/livez \
		&& echo "ok    mailpit answers" || echo "FAIL  mailpit does not answer.      Run: make up"
	@curl -s localhost:8100/t/$(ORG)/status | python3 -c 'import json, sys; m = json.load(sys.stdin)["monitors"]; d = [x["name"] for x in m if x["state"] == "down"]; print("ok    %d monitors, all up" % len(m) if m and not d else "FAIL  down: %s. Run: make demo-fix, wait 30 s, make demo-ready" % (", ".join(d) or "no public monitor at all"))' 2>/dev/null \
		|| echo "FAIL  no status page for $(ORG).      Run: make up, then make seed"

demo-watch: ## Follow worker and deliveries: failed checks, deliveries sent or failed, as they happen (Ctrl+C stops)
	$(DEV) logs -f --since 1m worker deliveries | grep --line-buffered -oE '"message": "(monitor [0-9]+ outcome=down[^"]*|delivery_(sent|failed)[^"]*)"'

demo-break: ## Stop shop's Redis: the deep monitor fails, the shallow one does not. Undo: make demo-fix
	$(SHOP) stop shop-redis

demo-fix: ## Start shop's Redis again
	$(SHOP) start shop-redis

demo-alerts: ## What the catcher's inboxes received, newest first: webhooks (alerts and destination tests) with their signatures, Slack lines
	@curl -s localhost:8400/ | python3 -c 'import json, sys; about = lambda b: (b["monitor"], "incident_state=%s" % b.get("incident_state", "-")) if "monitor" in b else ("destination=%s" % b["destination_id"],); [print(a["received_at"][11:19], a["inbox"], *((a["body"]["event"], *about(a["body"]), "signature=%s..." % a["headers"]["webhook-signature"][:16]) if "event" in a["body"] else (a["body"]["text"],)), sep="  ") for a in json.load(sys.stdin)]'

loadtest-up: ## Run api as it is load-tested: make loadtest-up WORKERS=8. Undo: make loadtest-down
	$(development_only)
	$(DEV) stop worker deliveries scheduler beat
	WEB_CONCURRENCY=$(WORKERS) $(LOADTEST) up -d --build --wait api

loadtest-seed: ## Create the load-test database, its tables and its data (needed once)
	$(development_only)
	$(require_loadtest_api)
	$(DEV) exec postgres sh -c 'psql -U "$$POSTGRES_USER" -d "$$POSTGRES_DB" -lqt | cut -d "|" -f 1 | grep -qw pulse_loadtest || createdb -U "$$POSTGRES_USER" pulse_loadtest'
	$(LOADTEST) exec api python manage.py migrate_all
	$(LOADTEST) exec -T api python manage.py shell < loadtest/seed.py

# A file target: Locust is installed the first time, and again when its pins change.
$(LOCUST): loadtest/requirements.txt
	python3 -m venv loadtest/.venv
	loadtest/.venv/bin/pip install --quiet -r loadtest/requirements.txt

loadtest: $(LOCUST) ## Run the load test: make loadtest USERS=50 RATE=5 DURATION=2m
	$(require_loadtest_api)
	$(LOCUST) -f loadtest/locustfile.py --headless -u $(USERS) -r $(RATE) -t $(DURATION) --host http://localhost:8100

loadtest-down: up ## Back to the development stack

# The comparison runs in projects of its own (loadtest/compose.compare.yaml), never
# in the development stack or its databases.
loadtest-compare: loadtest-compare-prepare loadtest-compare-continue ## Measure BASE against HEAD, all runs: make loadtest-compare BASE=main HEAD=HEAD RUNS=5. Undo: make loadtest-compare-down

loadtest-compare-prepare: $(LOCUST) ## Build BASE and HEAD and seed a database for each, without measuring
	$(COMPARE) prepare --base $(BASE) --head $(HEAD) --results $(RESULTS) --runs $(RUNS) --users $(USERS) --rate $(RATE) --warmup $(WARMUP) --duration $(DURATION) --workers $(WORKERS) --quiet $(QUIET)

loadtest-compare-run: ## Only the next run of a prepared comparison: make loadtest-compare-run RESULTS=loadtest/results/<file>.json
	$(COMPARE) run --results $(RESULTS)

loadtest-compare-continue: ## The runs left, the report, then removing it all: make loadtest-compare-continue RESULTS=loadtest/results/<file>.json
	$(COMPARE) run --all --results $(RESULTS)
	$(COMPARE) report --results $(RESULTS)
	$(COMPARE) down

loadtest-compare-report: ## Every run and each side's mean, min and max: make loadtest-compare-report RESULTS=loadtest/results/<file>.json
	$(COMPARE) report --results $(RESULTS)

loadtest-compare-down: ## Remove the comparison's containers, databases and images
	$(COMPARE) down

# A project of its own too (loadtest/compose.fairness.yaml).
loadtest-fairness: ## What one organization's bad targets cost the others: make loadtest-fairness BASE=main HEAD=HEAD PROCESSES=8. Undo: make loadtest-fairness-down
	python3 loadtest/fairness.py --commits $(BASE),$(HEAD) --workers $(PROCESSES) --results loadtest/results/fairness.jsonl

loadtest-fairness-down: ## Remove the fairness load test's containers, databases and keys
	FAIRNESS_IMAGE=none FAIRNESS_PORT=1 PULSE_SECRETS_KEY=none \
		docker compose -p pulse-fairness -f loadtest/compose.fairness.yaml down -v
	docker image ls -q pulse-fairness | sort -u | xargs -r docker image rm
	rm -f loadtest/results/fairness-seed-*.json
