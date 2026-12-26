"""The fairness load test (LOADTEST.md, Fairness between organizations): what one
organization's targets cost every other organization's checks and alerts.

Each commit gets a database seeded by loadtest/fairness_seed.py; each run works on a
copy of its own, on that commit's image, with an empty Redis. Nothing is removed here:
make loadtest-fairness-down does. Standard library only: it runs with the machine's
python3.
"""

import argparse
import base64
import json
import os
import re
import secrets
import statistics
import subprocess
import threading
import time
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROJECT = os.environ.get("FAIRNESS_PROJECT", "pulse-fairness")
PORT = os.environ.get("FAIRNESS_PORT", "18110")
PULSE = ("api", "worker", "deliveries", "scheduler", "beat")
INTERVAL_S = 30
# The monitors get due times over one interval, this long after beat starts.
FIRST_DUE_S = 15


@dataclass(frozen=True)
class Scenario:
    others: str
    """The other organizations' target: `fast`, or `flap`."""
    monitors: int = 0
    """How many `noisy` runs."""
    path: str = ""
    """What they check."""
    port: int = 8000
    organizations: int = 100
    each: int = 20
    """How many others there are, and the monitors of each."""
    also: int = 0
    """How many of the others check what `noisy` does, and are counted with it."""
    timeout_s: int = 10
    interval_s: int = INTERVAL_S
    """Of the monitors on `path`."""
    own_healthy: int = 0
    """Monitors of `noisy` on a healthy target, counted as the others are."""
    storm: bool = False
    """Their target goes down as the warm-up starts: three failed checks later, 60 to
    90 s, every incident opens."""
    receivers: int = 2
    """The webhooks of `noisy`."""
    receivers_hang: bool = False
    worker_down_s: int = 0
    """15 s into the measuring `worker` is killed, and started again after this long."""


SCENARIOS = {
    "alone": Scenario("fast"),
    "hanging": Scenario("fast", 50, "hang"),
    "three-hanging": Scenario("fast", 50, "hang", also=2),
    "three-hanging-30-s": Scenario(
        "fast", 50, "hang", also=2, timeout_s=30, interval_s=60
    ),
    "default-install": Scenario("fast", 50, "hang", organizations=75, each=10),
    "one-organization": Scenario("fast", 20, "hang", organizations=0, own_healthy=180),
    "refusing": Scenario("fast", 50, port=9),
    "worker-killed": Scenario("fast", worker_down_s=60),
    "flapping": Scenario("flap", 50, "hang"),
    "storm": Scenario("flap", 200, "shared", storm=True),
    "storm-hanging-receivers": Scenario(
        "flap", 200, "shared", storm=True, receivers_hang=True
    ),
    "storm-hanging-receivers-1000": Scenario(
        "flap", 200, "shared", storm=True, receivers=5, receivers_hang=True
    ),
}

# The due time each check answers: the last one its monitor was moved on from, whether
# that commit moves it when it claims or when the check starts. A message that waited a
# whole interval counts from the later due time: never later than it was. The 50 ms where
# they are joined: one check in about 6,000 is dated just before the move it answers.
TRIGGER = """
CREATE TABLE public.loadtest_due
    (org text, monitor_id bigint, due timestamptz, moved_at timestamptz);
CREATE FUNCTION public.loadtest_moved() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO public.loadtest_due
    VALUES (TG_TABLE_SCHEMA, NEW.id, OLD.next_check_at, clock_timestamp());
    RETURN NULL;
END $$;
DO $$ DECLARE s text; BEGIN
    FOR s IN SELECT schema_name FROM public.organizations
        WHERE schema_name <> 'public' LOOP
        EXECUTE format('CREATE TRIGGER loadtest_moved AFTER UPDATE OF next_check_at'
            ' ON %I.monitors FOR EACH ROW'
            ' WHEN (OLD.next_check_at <= clock_timestamp()'
            ' AND NEW.next_check_at <> OLD.next_check_at)'
            ' EXECUTE FUNCTION public.loadtest_moved()', s);
    END LOOP;
END $$;
VACUUM ANALYZE;
"""

# Whose checks a monitor's count with, by its organization's slug `o` and its url.
WHO = """CASE WHEN o = 'noisy' AND url = 'http://targets:8000/fast' THEN 'others'
    WHEN o = 'noisy' OR o LIKE 'org-%' AND substr(o, 5)::int < {also} THEN 'noisy'
    ELSE 'others' END"""

CONFIGURE = """
DO $$ DECLARE s text; o text; BEGIN
    FOR s, o IN SELECT schema_name, slug FROM public.organizations
        WHERE schema_name <> 'public' LOOP
        IF o LIKE 'org-%' AND substr(o, 5)::int < {organizations} THEN
            EXECUTE format('UPDATE %I.monitors SET url = CASE WHEN {flap}'
                ' THEN ''http://targets:8000/flap/'' || floor(random() * 240)'
                ' ELSE url END, next_check_at = {spread}'
                ' WHERE id IN (SELECT id FROM %I.monitors ORDER BY id LIMIT {each})',
                s, s);
        ELSIF o = 'noisy' THEN
            EXECUTE format('UPDATE %I.monitors SET next_check_at = {spread} WHERE id IN'
                ' (SELECT id FROM %I.monitors ORDER BY id DESC LIMIT {own_healthy})',
                s, s);
        END IF;
        IF o = 'noisy' OR o LIKE 'org-%' AND substr(o, 5)::int < {also} THEN
            EXECUTE format('UPDATE %I.monitors SET url = ''{url}'','
                ' timeout_s = {timeout}, interval_s = {interval},'
                ' next_check_at = {spread}'
                ' WHERE id IN (SELECT id FROM %I.monitors ORDER BY id LIMIT {noisy})',
                s, s);
        END IF;
    END LOOP;
END $$;
"""

# Every organization's rows in one table each, then the numbers.
GATHER = """
CREATE TEMP TABLE checks_all (org text, who text, monitor_id bigint, at timestamptz);
CREATE TEMP TABLE monitors_all (org text, who text, monitor_id bigint);
CREATE TEMP TABLE alerts_all (who text, at timestamptz, first_attempt timestamptz);
CREATE TEMP TABLE deliveries_all (who text, status text, reason text, waits bool);
CREATE FUNCTION pg_temp.who(o text, url text) RETURNS text LANGUAGE sql
    AS $$ SELECT {who} $$;
DO $$ DECLARE s text; o text; w text; BEGIN
    FOR s, o IN SELECT schema_name, slug FROM public.organizations
                WHERE schema_name <> 'public' LOOP
        w := pg_temp.who(o, '');
        EXECUTE format('INSERT INTO monitors_all SELECT %L, pg_temp.who(%L, url), id'
            ' FROM %I.monitors WHERE next_check_at < now() + interval ''1 day''',
            s, o, s);
        EXECUTE format('INSERT INTO checks_all SELECT m.org, m.who, m.monitor_id,'
            ' c.checked_at FROM %I.checks c JOIN monitors_all m'
            ' ON m.org = %L AND m.monitor_id = c.monitor_id', s, s);
        EXECUTE format('INSERT INTO alerts_all SELECT %L, a.created_at,'
            ' (SELECT min(t.started_at) FROM %I.deliveries d'
            '  JOIN %I.delivery_attempts t ON t.delivery_id = d.id'
            '  WHERE d.notification_id = a.notification_id)'
            ' FROM %I.alerts a WHERE a.kind = ''opened''', w, s, s, s);
        EXECUTE format('INSERT INTO deliveries_all SELECT %L, status, reason,'
            ' next_attempt_at IS NOT NULL FROM %I.deliveries', w, s);
    END LOOP;
END $$;
CREATE INDEX ON public.loadtest_due (org, monitor_id, moved_at);
ANALYZE public.loadtest_due;
WITH late AS (
    SELECT c.who, extract(epoch FROM c.at - d.due) AS s
    FROM checks_all c CROSS JOIN LATERAL (
        SELECT due FROM public.loadtest_due d
        WHERE d.org = c.org AND d.monitor_id = c.monitor_id
            AND d.moved_at <= c.at + interval '50 ms'
        ORDER BY moved_at DESC LIMIT 1
    ) d
    WHERE c.at BETWEEN {begin} AND {end}
), checks AS (
    SELECT who, json_build_object(
        'count', count(*),
        'late_p50_s', round(percentile_cont(0.5) WITHIN GROUP (ORDER BY s)::numeric, 2),
        'late_p95_s',
            round(percentile_cont(0.95) WITHIN GROUP (ORDER BY s)::numeric, 2),
        'late_max_s', round(max(s)::numeric, 2)) AS x
    FROM late GROUP BY who
), gaps AS (
    SELECT who, extract(epoch FROM
        lead(at, 1, {end}) OVER (PARTITION BY org, monitor_id ORDER BY at)
        - greatest(at, {begin})) AS s
    FROM (SELECT org, who, monitor_id, at FROM checks_all UNION ALL
          SELECT org, who, monitor_id, {begin} FROM monitors_all) seen
    WHERE at <= {end}
), told AS (
    SELECT who, extract(epoch FROM coalesce(first_attempt, {end}) - at) AS s,
           first_attempt IS NULL AS not_yet
    FROM alerts_all WHERE at BETWEEN {begin} AND {end}
), alerts AS (
    SELECT who, json_build_object(
        'opened', count(*),
        'not_attempted_yet', count(*) FILTER (WHERE not_yet),
        'first_attempt_p95_s',
            round(percentile_cont(0.95) WITHIN GROUP (ORDER BY s)::numeric, 2),
        'first_attempt_max_s', round(max(s)::numeric, 2)) AS x
    FROM told GROUP BY who
), outcomes AS (
    SELECT concat_ws(' ', status, nullif(reason, ''),
        CASE WHEN status = 'pending' AND NOT waits THEN 'no next attempt' END) AS k,
        count(*) AS n
    FROM deliveries_all WHERE who = 'noisy' GROUP BY 1
)
SELECT json_build_object(
    'checks', (SELECT json_object_agg(who, x) FROM checks),
    'others_gaps_over_60_s', (SELECT count(*) FROM gaps WHERE who = 'others' AND s > 60),
    'others_longest_gap_s',
        (SELECT round(max(s)::numeric, 1) FROM gaps WHERE who = 'others'),
    'alerts', (SELECT json_object_agg(who, x) FROM alerts),
    'noisy_deliveries', (SELECT json_object_agg(k, n) FROM outcomes));
"""

# Through manage.py shell: only Pulse can seal a destination's credentials.
ADD_RECEIVER = """
from django.utils import timezone
from notifications.models import Destination, DestinationType, Scope
from notifications.secrets import seal_credentials
from orgs import lookup

with lookup.find(slug="noisy"):
    d = Destination(
        scope=Scope.ORGANIZATION, name="hook-{n}", type=DestinationType.WEBHOOK,
        config={{"url": "http://targets:8000/…"}}, secret_created_at=timezone.now(),
    )
    url = "http://targets:8000/hooks/noisy/{n}"
    seal_credentials(d, {{"url": url, "secret": "whsec_loadtest"}})
    d.save()
"""

# Once a second: the longest wait for a lock, and the longest statement.
SAMPLE = """
SELECT coalesce(max(s) FILTER (WHERE waits), 0), coalesce(max(s), 0) FROM (
    SELECT extract(epoch FROM clock_timestamp() - query_start) AS s,
        wait_event_type IS NOT DISTINCT FROM 'Lock' AS waits
    FROM pg_stat_activity
    WHERE datname = current_database() AND state = 'active' AND pid <> pg_backend_pid()
) running \\watch i=1 c={samples}
"""

# Once a second: the messages waiting for `worker`, then for `deliveries`.
QUEUE_LENGTHS = """
for n in $(seq {samples}); do redis-cli LLEN celery; redis-cli LLEN deliveries; sleep 1; done
"""


TICK = re.compile(r"enqueue_due_checks\[[^]]+\] succeeded in ([\d.]+)s")


@dataclass(frozen=True)
class Side:
    """One commit: its image, its seeded database, the key that database's secrets are
    sealed with and each organization's API key."""

    image: str
    seeded: str
    secrets_key: str
    keys: dict[str, str]


def sh(*args: str, **kwargs) -> str:
    done = subprocess.run(args, cwd=ROOT, text=True, capture_output=True, **kwargs)
    if done.returncode:
        raise SystemExit(f"{' '.join(args)[:200]}\n{done.stdout}{done.stderr}")
    return done.stdout


def compose(*args: str) -> list[str]:
    file = "loadtest/compose.fairness.yaml"
    return ["docker", "compose", "-p", PROJECT, "-f", file, *args]


def environment(
    image: str, db: str, secrets_key: str, workers: int = 8
) -> dict[str, str]:
    return {
        **os.environ,
        "FAIRNESS_IMAGE": image,
        "FAIRNESS_DB": db,
        "FAIRNESS_PORT": PORT,
        "FAIRNESS_WORKERS": str(workers),
        "PULSE_SECRETS_KEY": secrets_key,
    }


PSQL = ("exec", "-T", "postgres", "psql", "-U", "pulse", "-qAt", "-f", "-", "-d")


def psql(env: dict[str, str], db: str, sql: str) -> str:
    return sh(*compose(*PSQL, db, "-v", "ON_ERROR_STOP=1"), env=env, input=sql)


def say(message: str) -> None:
    print(time.strftime("%H:%M:%S"), message, flush=True)


def prepare(commit: str, folder: Path) -> Side:
    """Built and seeded once: later runs of the commit find it in `folder`."""
    sha = sh("git", "rev-parse", "--short=8", f"{commit}^{{commit}}").strip()
    kept = folder / f"fairness-seed-{sha}.json"
    if kept.exists():
        return Side(**json.loads(kept.read_text()))
    image, seeded = f"{PROJECT}:{sha}", f"seeded_{sha}_{int(time.time())}"
    say(f"{commit}: building {image}")
    archive = subprocess.Popen(
        ["git", "archive", sha], cwd=ROOT, stdout=subprocess.PIPE
    )
    subprocess.run(
        ["docker", "build", "--quiet", "--target", "runtime", "-t", image, "-"],
        stdin=archive.stdout,
        check=True,
    )
    # Its own: a key published in the repository fails the start checks (pulse.E033).
    secrets_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    env = environment(image, seeded, secrets_key)
    sh(*compose("up", "-d", "--wait", "postgres", "redis"), env=env)
    psql(env, "postgres", f"CREATE DATABASE {seeded}")
    manage = compose("run", "--rm", "-T", "api", "python", "manage.py")
    sh(*manage, "migrate_all", env=env)
    seed = (ROOT / "loadtest/fairness_seed.py").read_text()
    out = sh(*manage, "shell", env=env, input=seed)
    keys = dict(
        line.split()[1:] for line in out.splitlines() if line.startswith("KEY ")
    )
    if len(keys) != 101:
        raise SystemExit(f"seeding failed:\n{out}")
    psql(env, seeded, TRIGGER)
    say(f"{commit}: seeded")
    side = Side(image, seeded, secrets_key, keys)
    kept.write_text(json.dumps(asdict(side)))
    return side


class Reader(threading.Thread):
    """GET /monitors/ of ten organizations, once a second each."""

    def __init__(self, keys: dict[str, str]) -> None:
        super().__init__(daemon=True)
        self.keys = [(slug, keys[slug]) for slug in sorted(keys) if slug != "noisy"]
        self.took_ms: list[float] = []
        self.failed = 0
        self.done = threading.Event()

    def run(self) -> None:
        while not self.done.is_set():
            for slug, key in self.keys[:10]:
                request = urllib.request.Request(
                    f"http://127.0.0.1:{PORT}/t/{slug}/monitors/",
                    headers={"Authorization": f"Bearer {key}"},
                )
                began = time.perf_counter()
                try:
                    urllib.request.urlopen(request, timeout=10).read()
                    self.took_ms.append((time.perf_counter() - began) * 1000)
                except OSError:
                    self.failed += 1
                self.done.wait(0.1)


def ask_targets(env: dict[str, str], method: str, path: str) -> str:
    request = f"u.Request('http://localhost:8000{path}', method='{method}')"
    code = f"import urllib.request as u; print(u.urlopen({request}).read().decode())"
    return sh(*compose("exec", "-T", "targets", "python", "-c", code), env=env).strip()


def add_receiver(env: dict[str, str], n: int) -> None:
    manage = compose("exec", "-T", "api", "python", "manage.py", "shell")
    sh(*manage, env=env, input=ADD_RECEIVER.format(n=n))


def wait_until_quiet(limit: float) -> float:
    """A busy machine's numbers say nothing about Pulse. The 1-minute load average
    counts the last run too, so this is also the pause between two runs."""
    deadline = time.monotonic() + 1800
    while (load := os.getloadavg()[0]) >= limit:
        if time.monotonic() > deadline:
            raise SystemExit(
                f"The machine stayed busy (load {load:.1f}): not measured."
            )
        time.sleep(3)
    return load


def run_once(
    side: Side, scenario: str, workers: int, warm_up_s: int, measured_s: int
) -> dict:
    db = f"run_{int(time.time())}"
    env = environment(side.image, db, side.secrets_key, workers)
    case = SCENARIOS[scenario]
    sh(*compose("up", "-d", "--wait", "postgres"), env=env)
    psql(env, "postgres", f"CREATE DATABASE {db} TEMPLATE {side.seeded}")
    # Its data is on tmpfs: a new container is an empty Redis.
    sh(*compose("up", "-d", "--wait", "--force-recreate", "redis"), env=env)
    services = (*PULSE, "targets")
    sh(*compose("up", "-d", "--force-recreate", *services), env=env)
    configured = CONFIGURE.format(
        flap="true" if case.others == "flap" else "false",
        spread=f"now() + interval ''{FIRST_DUE_S} s'' + random() * interval ''30 s''",
        organizations=case.organizations,
        each=case.each,
        own_healthy=case.own_healthy,
        also=case.also,
        timeout=case.timeout_s,
        interval=case.interval_s,
        noisy=case.monitors,
        url=f"http://targets:{case.port}/{case.path}",
    )
    for n in range(2, case.receivers):
        add_receiver(env, n)
    psql(env, db, configured)
    time.sleep(FIRST_DUE_S)
    if case.storm:
        ask_targets(env, "POST", "/shared/down")
    if case.receivers_hang:
        ask_targets(env, "POST", "/receivers/hang")
    time.sleep(warm_up_s)
    ask_targets(env, "GET", "/stats")
    reader = Reader(side.keys)
    reader.start()
    sampler = subprocess.Popen(
        compose(*PSQL, db),
        cwd=ROOT,
        env=env,
        text=True,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    )
    assert sampler.stdin is not None and sampler.stdout is not None
    sampler.stdin.write(SAMPLE.format(samples=measured_s))
    sampler.stdin.close()
    lengths = subprocess.Popen(
        compose(
            "exec", "-T", "redis", "sh", "-c", QUEUE_LENGTHS.format(samples=measured_s)
        ),
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
    )
    assert lengths.stdout is not None
    begin = psql(env, db, "SELECT clock_timestamp()").strip()
    ends = time.monotonic() + measured_s
    if case.worker_down_s:
        time.sleep(15)
        sh(*compose("kill", "-s", "KILL", "worker"), env=env)
        time.sleep(case.worker_down_s)
        sh(*compose("start", "worker"), env=env)
    time.sleep(max(ends - time.monotonic(), 0))
    end = psql(env, db, "SELECT clock_timestamp()").strip()
    load_average = os.getloadavg()[0]
    worker = sh(*compose("ps", "-q", "worker"), env=env).strip()
    memory = sh("docker", "stats", "--no-stream", "--format", "{{.MemUsage}}", worker)
    memory = memory.split(" / ")[0]
    reader.done.set()
    sampler.terminate()
    lengths.terminate()
    queued = [int(line) for line in lengths.stdout.read().split()]
    samples = [line.split("|") for line in sampler.stdout.read().split()]
    hanging = json.loads(ask_targets(env, "GET", "/stats"))["hanging_at_most"]
    logs = sh(*compose("logs", "--no-log-prefix", *PULSE), env=env)
    ticks = [float(took) for took in TICK.findall(logs)]
    sh(*compose("stop", "-t", "0", *PULSE), env=env)
    span = {"begin": f"'{begin}'::timestamptz", "end": f"'{end}'::timestamptz"}
    who = WHO.format(also=case.also)
    numbers = json.loads(psql(env, db, GATHER.format(who=who, **span)))
    return {
        "image": side.image,
        "database": db,
        "scenario": scenario,
        "workers": workers,
        "measured_s": measured_s,
        "load_average": round(load_average, 1),
        **numbers,
        "noisy_hanging_at_most": hanging,
        "api_p95_ms": round(statistics.quantiles(reader.took_ms, n=20)[-1], 1),
        "api_requests": len(reader.took_ms),
        "api_failed": reader.failed,
        "longest_lock_wait_s": round(max(float(lock) for lock, _ in samples), 2),
        "longest_statement_s": round(max(float(any_) for _, any_ in samples), 2),
        "worker_memory": memory,
        "checks_queue_at_most": max(queued[::2]),
        "deliveries_queue_at_most": max(queued[1::2]),
        "tick_p50_s": round(statistics.median(ticks), 2),
        "tick_max_s": round(max(ticks), 2),
        "error_lines": logs.count('"level": "ERROR"'),
        "held_back_lines": logs.count("wait behind the organization's own"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commits", default="main,HEAD", help="compared, in turn")
    parser.add_argument("--scenarios", default=",".join(SCENARIOS))
    parser.add_argument("--workers", default="8", help="processes of `worker`")
    parser.add_argument("--runs", type=int, default=1, help="of each combination")
    parser.add_argument("--warm-up", type=int, default=60)
    parser.add_argument("--measure", type=int, default=120)
    parser.add_argument(
        "--quiet", type=float, default=4, help="wait for a load average below"
    )
    parser.add_argument("--results", type=Path, required=True)
    args = parser.parse_args()
    unknown = set(args.scenarios.split(",")) - set(SCENARIOS)
    if unknown:
        raise SystemExit(f"no such scenario: {', '.join(sorted(unknown))}")
    folder = args.results.parent
    folder.mkdir(parents=True, exist_ok=True)
    sides = {commit: prepare(commit, folder) for commit in args.commits.split(",")}
    for number in range(args.runs):
        for scenario in args.scenarios.split(","):
            for workers in map(int, args.workers.split(",")):
                for commit, side in sides.items():
                    quiet = wait_until_quiet(args.quiet)
                    say(f"{number + 1}: {scenario}, {workers} processes, {commit}")
                    result = run_once(
                        side, scenario, workers, args.warm_up, args.measure
                    )
                    result = {"commit": commit, "load_before": quiet, **result}
                    with args.results.open("a") as file:
                        file.write(json.dumps(result) + "\n")
                    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    main()
