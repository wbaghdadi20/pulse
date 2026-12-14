"""The load-test comparison of two commits (LOADTEST.md, Comparing two commits).

Each commit runs as its own Compose project (loadtest/compose.compare.yaml) with its
own Postgres, seeded by that commit's loadtest/seed.py. Runs alternate base, head,
base, head, one at a time: the other side is stopped. Everything measured is written
to one JSON file under loadtest/results/. Run through make (Makefile, loadtest-compare).
Standard library only: it runs with the machine's python3.
"""

import argparse
import ast
import base64
import datetime
import hashlib
import json
import os
import platform
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
COMPOSE_FILE = "loadtest/compose.compare.yaml"
LOCUSTFILE = "loadtest/locustfile_compare.py"
SIDES = ("base", "head")
PORTS = {"base": 18101, "head": 18102}
# A key of the run's own: a key published in the repository fails the start checks
# with DEBUG off (pulse.E033). Load test data holds no secret to keep.
SECRETS_KEY = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
ENDPOINTS = ("monitor list", "uptime, 30 days", "status page")
LOCUST = ROOT / "loadtest/.venv/bin/locust"
PSQL = ["exec", "-T", "postgres", "psql", "-U", "pulse", "-d", "pulse_loadtest"]
# Seconds the load average must stay under the gate before a run starts.
QUIET_FOR = 120
# Another container above this share of one core during a run sets its pair aside.
OTHERS_BUSY_PCT = 10.0
# The files that decide what is measured: a run refuses if one changed since prepare.
TOOL_FILES = (LOCUSTFILE, COMPOSE_FILE, "loadtest/compare.py")


def sh(*args: str, **kwargs) -> str:
    """Runs a command in the repository's root and returns what it printed."""
    result = subprocess.run(
        args, cwd=ROOT, check=True, text=True, capture_output=True, **kwargs
    )
    return result.stdout


def compose(side: str, setup: dict, *args: str, **kwargs) -> str:
    env = {
        **os.environ,
        "COMPARE_IMAGE": setup["sides"][side]["image"],
        "COMPARE_PORT": str(PORTS[side]),
        "PULSE_SECRETS_KEY": SECRETS_KEY,
        "WEB_CONCURRENCY": str(setup["workload"]["workers"]),
    }
    project = f"pulse-compare-{side}"
    return sh(
        "docker", "compose", "-p", project, "-f", COMPOSE_FILE, *args, env=env, **kwargs
    )


def fingerprints() -> dict:
    return {
        name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
        for name in TOOL_FILES
    }


def stamp(side: str, setup: dict) -> str:
    """The comment prepare left on the side's database: which comparison it is."""
    return compose(
        side,
        setup,
        *PSQL,
        "-tA",
        "-c",
        "SELECT shobj_description(oid, 'pg_database') FROM pg_database "
        "WHERE datname = 'pulse_loadtest'",
    ).strip()


def say(message: str) -> None:
    print(message, flush=True)


def wait_for_api(side: str) -> None:
    url = f"http://127.0.0.1:{PORTS[side]}/health"
    for _ in range(120):
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise SystemExit(f"{side}: api did not answer {url} within a minute")


def busy_others() -> dict[str, float]:
    """Other containers above OTHERS_BUSY_PCT of a core right now."""
    stats = sh("docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}")
    busy = {}
    for line in stats.split("\n"):
        name, _, cpu = line.rpartition(" ")
        if name and not name.startswith("pulse-compare-"):
            if float(cpu.rstrip("%")) > OTHERS_BUSY_PCT:
                busy[name] = float(cpu.rstrip("%"))
    return busy


def wait_until_quiet(limit: float) -> list[float]:
    """Waits until, for QUIET_FOR seconds in a row, the 1-minute load average stays
    under limit and no other container is busy; gives up after 30 minutes."""
    quiet_since = None
    deadline = time.monotonic() + 1800
    while time.monotonic() < deadline:
        load = os.getloadavg()
        if load[0] >= limit or busy_others():
            quiet_since = None
        elif quiet_since is None:
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since >= QUIET_FOR:
            return [round(n, 2) for n in load]
        time.sleep(3)
    raise SystemExit(
        f"The machine stayed busy (load {load[0]:.2f}): run it again later."
    )


class OthersWatch(threading.Thread):
    """Samples every other container's CPU through a run and keeps each one's peak."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.done = threading.Event()
        self.peaks: dict[str, float] = {}

    def run(self) -> None:
        while not self.done.is_set():
            stats = sh(
                "docker", "stats", "--no-stream", "--format", "{{.Name}} {{.CPUPerc}}"
            )
            for line in stats.split("\n"):
                name, _, cpu = line.rpartition(" ")
                if name and not name.startswith("pulse-compare-"):
                    value = float(cpu.rstrip("%"))
                    self.peaks[name] = max(self.peaks.get(name, 0.0), value)
            self.done.wait(5)


def counted(runs: list[dict]) -> list[dict]:
    return [r for r in runs if not r["set_aside"]]


def pairs(runs: list[dict]) -> list[tuple[dict, dict]]:
    """Counted runs as (base, head) pairs, in the order they ran."""
    kept = counted(runs)
    return [(kept[i], kept[i + 1]) for i in range(0, len(kept) - 1, 2)]


def start(side: str, setup: dict) -> None:
    other = SIDES[1 - SIDES.index(side)]
    compose(other, setup, "stop")
    compose(side, setup, "up", "-d", "--wait")
    wait_for_api(side)


def machine() -> dict:
    cpuinfo = Path("/proc/cpuinfo").read_text()
    model = next(
        line.split(":", 1)[1].strip()
        for line in cpuinfo.splitlines()
        if line.startswith("model name")
    )
    meminfo = Path("/proc/meminfo").read_text().splitlines()
    memory_kb = int(
        next(line for line in meminfo if line.startswith("MemTotal")).split()[1]
    )
    return {
        "cpu": model,
        "logical_cpus": os.cpu_count(),
        "ram_gb": round(memory_kb / 1024 / 1024, 1),
        "kernel": platform.release(),
        "docker": sh("docker", "version", "--format", "{{.Server.Version}}").strip(),
    }


def mix() -> dict:
    """The task weights, read from the Locust file so they are written down once."""
    tree = ast.parse((ROOT / LOCUSTFILE).read_text())
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "MIX":
            return ast.literal_eval(node.value)
    raise SystemExit(f"No MIX in {LOCUSTFILE}")


def describe(side: str, setup: dict) -> dict:
    """What the side runs on, read from its running containers."""

    def query(sql: str) -> str:
        return compose(side, setup, *PSQL, "-tA", "-c", sql).strip()

    # Before the commit that added organizations, everything is in public and the
    # URLs have no prefix.
    schema = ""
    if query("SELECT to_regclass('public.organizations') IS NOT NULL") == "t":
        schema = query("SELECT schema_name FROM organizations WHERE slug = 'loadtest'")
    rows = query(
        f'SET search_path TO "{schema or "public"}", public; '
        "SELECT (SELECT count(*) FROM users), (SELECT count(*) FROM monitors), "
        "(SELECT count(*) FROM checks), (SELECT count(*) FROM incidents), "
        "(SELECT count(*) FROM pg_namespace WHERE nspname LIKE 'org\\_%')"
    ).splitlines()[-1]
    users, monitors, checks, incidents, organizations = (
        int(n) for n in rows.split("|")
    )
    django = json.loads(
        compose(
            side,
            setup,
            "exec",
            "-T",
            "api",
            "python",
            "-c",
            "import json, runpy, django, gunicorn, sys; "
            "c = runpy.run_path('gunicorn.conf.py'); "
            "from django.conf import settings; d = settings.DATABASES['default']; "
            "print(json.dumps({'python': sys.version.split()[0], "
            "'django': django.get_version(), 'gunicorn': gunicorn.__version__, "
            "'gunicorn_workers': c['workers'], "
            "'gunicorn_worker_class': c.get('worker_class', 'sync'), "
            "'gunicorn_threads': c.get('threads', 1), "
            "'conn_max_age': d.get('CONN_MAX_AGE', 0), "
            "'conn_health_checks': d.get('CONN_HEALTH_CHECKS', False)}))",
        ).splitlines()[-1]
    )
    postgres = {
        name: query(f"SHOW {name}")
        for name in ("server_version", "shared_buffers", "max_connections", "work_mem")
    }
    return {
        "users": users,
        "monitors": monitors,
        "checks": checks,
        "incidents": incidents,
        "organizations": organizations,
        "schema": schema or "public",
        "prefix": "/t/loadtest" if schema else "",
        "postgres": postgres,
        "app": django,
    }


def prepare(args: argparse.Namespace) -> None:
    results = Path(args.results)
    if results.exists():
        raise SystemExit(
            f"{results} exists. Measure again with another RESULTS=, or delete it."
        )
    projects = sh(
        "docker", "ps", "--all", "--format", '{{.Label "com.docker.compose.project"}}'
    ).split()
    existing = " ".join(sorted({p for p in projects if p.startswith("pulse-compare-")}))
    if existing.strip():
        raise SystemExit(
            "A comparison is set up already (pulse-compare-base, pulse-compare-head). "
            "If nobody is using it: make loadtest-compare-down"
        )
    if seconds(args.warmup) < 1 or seconds(args.duration) < 1:
        raise SystemExit("WARMUP and DURATION must be at least 1s.")
    locust_version = sh(str(LOCUST), "--version").split()[1]
    prepared = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    setup: dict = {
        "prepared": prepared,
        "stamp": f"{results.name} {prepared}",
        "tool": {
            "commit": sh("git", "rev-parse", "HEAD").strip(),
            "uncommitted_changes": bool(
                sh(
                    "git",
                    "status",
                    "--porcelain",
                    "--untracked-files=no",
                    "--",
                    "loadtest",
                    "Makefile",
                )
            ),
            "sha256": fingerprints(),
        },
        "machine": machine(),
        "workload": {
            "locustfile": LOCUSTFILE,
            "locust": locust_version,
            "mix": mix(),
            "users": args.users,
            "spawn_rate": args.rate,
            "warmup_s": seconds(args.warmup),
            "measured_s": seconds(args.duration),
            "measured_from": "every user started and the warm-up over: no login, no ramp-up",
            "workers": args.workers,
            "quiet_load": args.quiet,
            "quiet_for_s": QUIET_FOR,
            "set_aside_when_another_container_cpu_over_pct": OTHERS_BUSY_PCT,
            "runs_per_side": args.runs,
            "order": "base, head, base, head, ...; the other side stopped during a run",
        },
        "sides": {},
    }
    for side, ref in zip(SIDES, (args.base, args.head), strict=True):
        commit = sh("git", "rev-parse", f"{ref}^{{commit}}").strip()
        setup["sides"][side] = {
            "ref": ref,
            "commit": commit,
            "image": f"pulse-compare:{commit[:12]}",
            "prefix": "",
            "port": PORTS[side],
        }
    for side in SIDES:
        about = setup["sides"][side]
        say(f"{side}: building {about['ref']} ({about['commit'][:12]})")
        archive = subprocess.Popen(
            ["git", "archive", about["commit"]], cwd=ROOT, stdout=subprocess.PIPE
        )
        subprocess.run(
            [
                "docker",
                "build",
                "--quiet",
                "--target",
                "runtime",
                "-t",
                about["image"],
                "-",
            ],
            stdin=archive.stdout,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        if archive.wait() != 0:
            raise SystemExit(f"git archive {about['commit']} failed")
        start(side, setup)
        commands = compose(
            side,
            setup,
            "exec",
            "-T",
            "api",
            "python",
            "manage.py",
            "help",
            "--commands",
        )
        # migrate_all from organizations on: it also creates the template schema.
        migrate = "migrate_all" if "migrate_all" in commands.split() else "migrate"
        say(f"{side}: manage.py {migrate}, then its own loadtest/seed.py")
        compose(side, setup, "exec", "-T", "api", "python", "manage.py", migrate)
        seed = sh("git", "show", f"{about['commit']}:loadtest/seed.py")
        output = compose(
            side, setup, "exec", "-T", "api", "python", "manage.py", "shell", input=seed
        )
        compose(
            side,
            setup,
            "exec",
            "-T",
            "postgres",
            "vacuumdb",
            "-U",
            "pulse",
            "-d",
            "pulse_loadtest",
            "--analyze",
            "--quiet",
        )
        about["migrate"] = migrate
        about["seed_said"] = output.strip().splitlines()[-1]
        about.update(describe(side, setup))
        compose(
            side,
            setup,
            *PSQL,
            "-c",
            f"COMMENT ON DATABASE pulse_loadtest IS '{setup['stamp']}'",
        )
        say(f"{side}: {about['seed_said']}")
        compose(side, setup, "stop")
    results.parent.mkdir(parents=True, exist_ok=True)
    write(results, {"setup": setup, "runs": []})
    say(f"Prepared: {results}")


def write(results: Path, data: dict) -> None:
    results.write_text(json.dumps(data, indent=2) + "\n")


def seconds(text: str) -> int:
    """Locust's way of writing a time, 2m or 1m30s or 90s, in seconds."""
    parts = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?", text)
    if not parts or not text:
        raise SystemExit(f"Not a time: {text}. Write it as 2m, 1m30s or 90s.")
    hours, minutes, secs = (int(n or 0) for n in parts.groups())
    return 3600 * hours + 60 * minutes + secs


def locust(setup: dict, side: str, folder: str) -> tuple[str, str]:
    """One Locust run: every user starts, then the warm-up, then the measured part.
    Returns when the measuring began and ended, as the Locust file logged them."""
    workload = setup["workload"]
    # -t only as a backstop: the Locust file stops the run after the measured part.
    backstop = workload["warmup_s"] + workload["measured_s"] + 300
    done = subprocess.run(
        [
            str(LOCUST),
            "-f",
            LOCUSTFILE,
            "--headless",
            "-u",
            str(workload["users"]),
            "-r",
            str(workload["spawn_rate"]),
            "-t",
            f"{backstop}s",
            "--host",
            f"http://127.0.0.1:{PORTS[side]}",
            f"--prefix={setup['sides'][side]['prefix']}",
            f"--warmup={workload['warmup_s']}",
            f"--measure={workload['measured_s']}",
            f"--summary={folder}/summary.json",
            "--only-summary",
        ],
        cwd=ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    began = re.search(r"measuring from (\S+)", done.stderr)
    ended = re.search(r"measured until (\S+)", done.stderr)
    if not began or not ended:
        raise SystemExit(
            f"Locust did not finish its measured part:\n{done.stderr[-2000:]}"
        )
    return began[1], ended[1]


def read_summary(path: Path) -> dict:
    """The measured part's numbers, as the Locust file wrote them when it ended."""
    summary = json.loads(path.read_text())
    missing = [
        name
        for name in (*ENDPOINTS, "all")
        if not summary.get(name, {}).get("requests")
    ]
    if missing:
        raise SystemExit(f"No requests counted for {', '.join(missing)}: not recorded.")
    return {name: summary[name] for name in (*ENDPOINTS, "all")}


def inside_django(side: str, setup: dict, began: str, ended: str) -> dict:
    """Mean duration_ms of each endpoint in api's request log, measured part only."""
    prefix = setup["sides"][side]["prefix"]
    times: dict[str, list[int]] = {name: [] for name in ENDPOINTS}
    log = compose(
        side,
        setup,
        "logs",
        "--no-log-prefix",
        "--since",
        began,
        "--until",
        ended,
        "api",
    )
    for line in log.splitlines():
        if not line.startswith("{"):
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        path = str(entry.get("path", ""))
        if "duration_ms" not in entry or not path.startswith(prefix):
            continue
        path = path[len(prefix) :]
        name = {"/monitors/": "monitor list", "/status": "status page"}.get(path)
        if name is None and path.startswith("/monitors/") and path.endswith("/uptime/"):
            name = "uptime, 30 days"
        if name:
            times[name].append(int(entry["duration_ms"]))
    if not all(times.values()):
        raise SystemExit(f"api logged no request for some endpoint: {log[-2000:]}")
    return {name: round(sum(t) / len(t), 2) for name, t in times.items()}


def run(args: argparse.Namespace) -> None:
    results = Path(args.results)
    data = json.loads(results.read_text())
    setup = data["setup"]
    if fingerprints() != setup["tool"]["sha256"]:
        raise SystemExit(
            f"{', '.join(TOOL_FILES)} changed since prepare: the runs would not be "
            "the same. Measure again from loadtest-compare-prepare."
        )
    for side in SIDES:
        image = setup["sides"][side]["image"]
        if subprocess.run(
            ["docker", "image", "inspect", image], capture_output=True
        ).returncode:
            raise SystemExit(
                f"No image {image}: prepare again (make loadtest-compare-prepare)."
            )
    total = 2 * setup["workload"]["runs_per_side"]
    while len(counted(data["runs"])) < total:
        number = len(data["runs"]) + 1
        # Counted runs alternate base, head; a pair set aside is run again.
        side = SIDES[len(counted(data["runs"])) % 2]
        say(f"Run {number}: {side} ({setup['sides'][side]['ref']})")
        quiet = wait_until_quiet(setup["workload"]["quiet_load"])
        start(side, setup)
        if stamp(side, setup) != setup["stamp"]:
            raise SystemExit(
                f"{side}'s database is not the one prepared for {results}: "
                "make loadtest-compare-down, then prepare again."
            )
        load = os.getloadavg()
        watch = OthersWatch()
        watch.start()
        with tempfile.TemporaryDirectory() as folder:
            began, ended = locust(setup, side, folder)
            watch.done.set()
            watch.join()
            endpoints = read_summary(Path(folder) / "summary.json")
        # Peaks only, highest first: other containers' names are not this project's.
        peaks = sorted(watch.peaks.values(), reverse=True)
        busy = [f"{v:.0f}%" for v in peaks if v > OTHERS_BUSY_PCT]
        entry = {
            "run": number,
            "side": side,
            "commit": setup["sides"][side]["commit"],
            "measured_from": began,
            "measured_until": ended,
            "load_average_when_quiet": quiet,
            "load_average_before": [round(n, 2) for n in load],
            "load_average_after": [round(n, 2) for n in os.getloadavg()],
            "other_containers_peak_cpu_pct": peaks,
            "set_aside": ""
            if not busy
            else f"other containers busy during the run: {', '.join(busy)} of a core",
            "endpoints": endpoints,
            "inside_django_mean_ms": inside_django(side, setup, began, ended),
        }
        if busy and side == "head":
            # Its base run is set aside with it, so the pair is run again.
            counted(data["runs"])[-1]["set_aside"] = (
                f"its pair, run {number}, was set aside"
            )
        data["runs"].append(entry)
        write(results, data)
        compose(side, setup, "stop")
        every = endpoints["all"]
        say(
            f"  {every['requests_per_s']} requests/s, p95 {every['p95_ms']:.0f} ms, "
            f"{every['failures']} failures"
            + (f"; set aside, {entry['set_aside']}" if busy else "")
        )
        if not args.all:
            break
    if len(counted(data["runs"])) >= total:
        say(f"All {total} counted runs are in {results}")


def spread(values: list[float]) -> dict:
    mean = sum(values) / len(values)
    return {
        "mean": mean,
        "min": min(values),
        "max": max(values),
        "spread_pct": 100 * (max(values) - min(values)) / mean if mean else 0.0,
    }


def report(args: argparse.Namespace) -> None:
    data = json.loads(Path(args.results).read_text())
    setup = data["setup"]
    every_run, sides, workload = data["runs"], setup["sides"], setup["workload"]
    runs = counted(every_run)
    names = (*ENDPOINTS, "all")
    machine = setup["machine"]
    for side in SIDES:
        about = sides[side]
        say(
            f"{side}: {about['ref']} at {about['commit']}, {about['seed_said']}, "
            f"{about['organizations']} organizations, Postgres "
            f"{about['postgres']['server_version'].split()[0]} "
            f"(shared_buffers {about['postgres']['shared_buffers']}), gunicorn "
            f"{about['app']['gunicorn_workers']} {about['app']['gunicorn_worker_class']} "
            f"workers, CONN_MAX_AGE {about['app']['conn_max_age']}"
        )
    say(
        f"Machine: {machine['cpu']}, {machine['logical_cpus']} threads, "
        f"{machine['ram_gb']} GB. Load: {workload['users']} users, mix {workload['mix']}, "
        f"{workload['warmup_s']} s warm-up, {workload['measured_s']} s counted, "
        f"Locust {workload['locust']}.\n"
    )
    say(
        "Every run, requests/s (p50 / p95 / p99 ms), errors. A run set aside is "
        "listed, not counted:\n"
    )
    say(
        "| Run | Side | "
        + " | ".join(names)
        + " | Errors | Load: quiet, start, end | Busiest other container |"
    )
    say("| --- | --- |" + " --- |" * (len(names) + 3))
    for entry in every_run:
        cells = [
            f"{e['requests_per_s']:.1f} ({e['p50_ms']:.0f} / {e['p95_ms']:.0f} / {e['p99_ms']:.0f})"
            for e in (entry["endpoints"][name] for name in names)
        ]
        every = entry["endpoints"]["all"]
        errors = f"{every['failures']} of {every['requests']}"
        load = (
            f"{entry['load_average_when_quiet'][0]}, "
            f"{entry['load_average_before'][0]}, {entry['load_average_after'][0]}"
        )
        say(
            f"| {entry['run']} | {sides[entry['side']]['ref']} "
            f"({entry['commit'][:7]}) | "
            + " | ".join(cells)
            + f" | {errors} | {load} | {max(entry['other_containers_peak_cpu_pct'], default=0):.0f}% |"
            + (f" set aside: {entry['set_aside']}" if entry["set_aside"] else "")
        )
    say("\nPairs, base then head, as they ran: requests/s over all requests\n")
    say("| Pair | Runs | base | head | head / base |")
    say("| --- | --- | --- | --- | --- |")
    for number, (base, head) in enumerate(pairs(every_run), start=1):
        b, h = (r["endpoints"]["all"]["requests_per_s"] for r in (base, head))
        say(
            f"| {number} | {base['run']}, {head['run']} | {b:.1f} | {h:.1f} | {100 * h / b:.1f}% |"
        )
    say(
        "\nRequests/s over the runs of each side: mean, min to max, spread (max - min, of the mean):\n"
    )
    say("| Endpoint | base | head | head / base | Difference within the spread? |")
    say("| --- | --- | --- | --- | --- |")
    for name in names:
        per_side = {
            side: spread(
                [
                    r["endpoints"][name]["requests_per_s"]
                    for r in runs
                    if r["side"] == side
                ]
            )
            for side in SIDES
        }
        base, head = per_side["base"], per_side["head"]
        difference = abs(head["mean"] - base["mean"])
        noise = max(base["max"] - base["min"], head["max"] - head["min"])
        cells = [
            f"{s['mean']:.1f} ({s['min']:.1f} to {s['max']:.1f}, {s['spread_pct']:.1f}%)"
            for s in (base, head)
        ]
        verdict = "yes" if difference <= noise else "no"
        say(
            f"| {name} | {cells[0]} | {cells[1]} | {100 * head['mean'] / base['mean']:.1f}% | {verdict} |"
        )
    say("\nLatency over all requests, ms, mean of the runs (min to max):\n")
    say("| | base | head |")
    say("| --- | --- | --- |")
    for key in ("mean_ms", "p50_ms", "p95_ms", "p99_ms"):
        cells = []
        for side in SIDES:
            s = spread([r["endpoints"]["all"][key] for r in runs if r["side"] == side])
            cells.append(f"{s['mean']:.1f} ({s['min']:.0f} to {s['max']:.0f})")
        say(f"| {key[:-3]} | {cells[0]} | {cells[1]} |")
    say(
        "\nLocust keeps percentiles from 100 ms up to the nearest 10 ms; the mean is exact."
    )
    say("\nInside Django, mean ms per request, mean of the runs (min to max):\n")
    say("| Endpoint | base | head |")
    say("| --- | --- | --- |")
    for name in ENDPOINTS:
        cells = []
        for side in SIDES:
            s = spread(
                [r["inside_django_mean_ms"][name] for r in runs if r["side"] == side]
            )
            cells.append(f"{s['mean']:.2f} ({s['min']:.2f} to {s['max']:.2f})")
        say(f"| {name} | {cells[0]} | {cells[1]} |")


def remove_projects() -> None:
    """Both sides' containers and their databases, whatever state they are in."""
    for side in SIDES:
        sh(
            "docker",
            "compose",
            "-p",
            f"pulse-compare-{side}",
            "-f",
            COMPOSE_FILE,
            "down",
            "-v",
            env={
                **os.environ,
                "COMPARE_IMAGE": "none",
                "COMPARE_PORT": "0",
                "PULSE_SECRETS_KEY": SECRETS_KEY,
            },
        )


def down(args: argparse.Namespace) -> None:
    remove_projects()
    images = sh(
        "docker", "image", "ls", "pulse-compare", "--format", "{{.Repository}}:{{.Tag}}"
    ).split()
    if images:
        sh("docker", "image", "rm", *images)
    say("Removed the comparison's containers, databases and images.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    step = commands.add_parser(
        "prepare", help="Build both commits and seed their databases"
    )
    step.add_argument("--base", required=True)
    step.add_argument("--head", required=True)
    step.add_argument("--results", required=True)
    step.add_argument("--runs", type=int, default=5)
    step.add_argument("--users", type=int, default=50)
    step.add_argument("--rate", type=int, default=5)
    step.add_argument("--warmup", default="30s")
    step.add_argument("--duration", default="2m")
    step.add_argument("--workers", type=int, default=4)
    step.add_argument("--quiet", type=float, default=3.5)
    step.set_defaults(handler=prepare)
    step = commands.add_parser("run", help="The next run, or with --all every run left")
    step.add_argument("--results", required=True)
    step.add_argument("--all", action="store_true")
    step.set_defaults(handler=run)
    step = commands.add_parser(
        "report", help="Every run, and each side's mean, min, max"
    )
    step.add_argument("--results", required=True)
    step.set_defaults(handler=report)
    step = commands.add_parser("down", help="Remove both sides' containers and images")
    step.set_defaults(handler=down)
    args = parser.parse_args()
    try:
        args.handler(args)
    except subprocess.CalledProcessError as error:
        sys.exit(f"{' '.join(error.cmd)} failed:\n{error.stderr or ''}")


if __name__ == "__main__":
    main()
