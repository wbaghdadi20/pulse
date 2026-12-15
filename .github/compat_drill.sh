#!/usr/bin/env bash
# The release drill (docs/adr/0041): a release in the order operators run it, with
# the previous release's image and this commit's, against one Postgres and Redis.
#
#   .github/compat_drill.sh BASE_IMAGE HEAD_IMAGE ENV_FILE
#
# BASE_IMAGE is the previous release (ghcr.io/<repository>:<tag>), HEAD_IMAGE this
# commit's build. ENV_FILE holds the settings of both, pointing at an empty
# database, with PULSE_ALLOWED_PRIVATE_HOSTS naming the host a monitor checks this
# Pulse's own /health on. Port 8000 of the host must be free.
#
# The containers use the host's network (CI: PULSE_ALLOWED_PRIVATE_HOSTS=localhost).
# Where that does not reach the host's own ports (Docker Desktop), set
# COMPAT_NETWORK to a Docker network that has the Postgres and Redis: api joins it
# as `api` and publishes 127.0.0.1:8000 (PULSE_ALLOWED_PRIVATE_HOSTS=api).
#
# Phases, each ended by .github/compat_smoke.py:
#   1. seed on <base>: the previous release migrates the empty database and runs
#   2. old code on the new schema: this commit's migrate_all runs while it serves
#   3. new code: this commit's api, worker, scheduler and beat replace it
#   4. rolled back: the previous release's migrate_all (it applies nothing), then its
#      api, worker, scheduler and beat again
#
# Both images get a scheduler, as compose.yaml runs one: a release that routes the
# tick to the queue `scheduler` needs it; on one that does not, it waits idle.
# A migration registered as a planned stop (migrate_all.PLANNED_STOPS) skips the two
# old-code phases after the seed: the release then stops everything first.
set -euo pipefail

if [ "$#" -ne 3 ]; then
  sed -n '2,15p' "$0" >&2
  exit 2
fi
base=$1
head=$2
env_file=$3
url=http://localhost:8000
here=$(cd "$(dirname "$0")" && pwd)
state=$(mktemp)
network=${COMPAT_NETWORK:-host}
run="docker run --network $network --env-file $env_file"
if [ "$network" = host ]; then
  checked=$url
  serve=()
else
  checked=http://api:8000
  serve=(--network-alias api --publish 127.0.0.1:8000:8000)
fi

stop() {
  # The worker's grace period is the image's (ADR 0032): docker stop must wait for it.
  docker stop --time 80 compat-worker compat-scheduler >/dev/null 2>&1 || true
  docker rm --force compat-api compat-worker compat-scheduler compat-beat >/dev/null 2>&1 || true
}
finish() {
  status=$?
  if [ "$status" -ne 0 ]; then
    for container in compat-api compat-worker compat-scheduler compat-beat; do
      echo "== logs of $container"
      docker logs "$container" 2>&1 | tail -n 100 || true
    done
  fi
  stop
  rm -f "$state"
  exit "$status"
}
trap finish EXIT

start() {
  $run --detach --name compat-api "${serve[@]}" "$1" >/dev/null
  $run --detach --name compat-worker "$1" celery -A config --quiet worker --concurrency 2 >/dev/null
  $run --detach --name compat-scheduler "$1" celery -A config --quiet worker -Q scheduler --concurrency 1 >/dev/null
  $run --detach --name compat-beat "$1" celery -A config --quiet beat --schedule /tmp/celerybeat-schedule >/dev/null
  curl --fail --silent --show-error --retry 30 --retry-all-errors --retry-delay 1 "$url/ready" >/dev/null
}

smoke() {
  python3 "$here/compat_smoke.py" "$@" --url "$url" --checked "$checked" --state "$state" --container compat-api
}

echo "== seed on $base (${SECONDS} s)"
$run --rm "$base" python manage.py migrate_all --no-input --verbosity 0
start "$base"
smoke seed --phase seed

echo "== preflight of $head (${SECONDS} s)"
status=0
preflight=$($run --rm "$head" python manage.py migrate_all --preflight 2>&1) || status=$?
echo "$preflight"
if [ "$status" -ne 0 ]; then
  if ! grep -q "needs a planned stop" <<<"$preflight"; then
    exit 1
  fi
  echo "== planned stop: $base stopped before migrating (${SECONDS} s)"
  stop
  $run --rm "$head" python manage.py migrate_all --no-input
  start "$head"
  echo "== new code (${SECONDS} s)"
  smoke verify --phase new-code
  stops=$(grep '^  ' <<<"$preflight" | sed 's/^  //' | paste -sd ';' -)
  echo "::warning::This release needs a planned stop: $stops"
  if [ -n "${GITHUB_STEP_SUMMARY:-}" ]; then
    echo "This release needs a planned stop: $stops" >>"$GITHUB_STEP_SUMMARY"
  fi
  exit 0
fi

echo "== old code on the new schema (${SECONDS} s)"
$run --rm "$head" python manage.py migrate_all --no-input
smoke verify --phase old-on-new

echo "== new code (${SECONDS} s)"
stop
start "$head"
smoke verify --phase new-code

echo "== rolled back (${SECONDS} s)"
stop
migrated=$($run --rm "$base" python manage.py migrate_all --no-input --verbosity 1 2>&1) || {
  echo "$migrated"
  exit 1
}
echo "$migrated"
if grep -q "Applying " <<<"$migrated"; then
  echo "rolled back: the previous release's migrate_all applied a migration" >&2
  exit 1
fi
start "$base"
smoke verify --phase rolled-back

echo "The previous release ran on this commit's schema, and after a rollback (${SECONDS} s)."
