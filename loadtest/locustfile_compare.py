"""The comparison's users (LOADTEST.md, Comparing two commits): nine requests in ten
are signed in, the ones a change to tenancy reaches. Run by loadtest/compare.py:

    locust -f loadtest/locustfile_compare.py --prefix /t/loadtest --warmup 30 --measure 120 ...

--prefix is what comes before /status and /monitors/: /t/loadtest, or nothing for a
commit from before organizations. The names in the results leave it out, so both
sides' rows line up. --warmup and --measure: see measure_after_warmup.
"""

import datetime
import itertools
import json
import logging
import random

import gevent
from locust import FastHttpUser, constant, events, task

ACCOUNTS = 50
PASSWORD = "loadtest-only-not-a-secret"  # the one loadtest/seed.py gave every account
# Weights of the three requests; loadtest/compare.py writes them into its results.
MIX = {"monitor list": 45, "uptime, 30 days": 45, "status page": 10}

numbers = itertools.count()


@events.init_command_line_parser.add_listener
def add_options(parser, **kwargs) -> None:
    parser.add_argument("--prefix", default="/t/loadtest", help="Before each path")
    parser.add_argument("--warmup", type=int, default=0, help="Seconds not counted")
    parser.add_argument("--measure", type=int, default=0, help="Seconds counted")
    parser.add_argument("--summary", default="", help="JSON file for what was counted")


@events.init.add_listener
def measure_after_warmup(environment, **kwargs) -> None:
    """With --measure: once every user has started, wait --warmup seconds, count from
    zero for --measure seconds, then stop. The logins and the ramp-up are not counted."""
    options = environment.parsed_options
    if not options or not options.measure:
        return

    def now() -> str:
        return datetime.datetime.now(datetime.UTC).isoformat(timespec="milliseconds")

    def begin() -> None:
        environment.stats.reset_all()
        logging.info("measuring from %s", now())

    def numbers(entry) -> dict:
        return {
            "requests": entry.num_requests,
            "failures": entry.num_failures,
            "requests_per_s": round(entry.total_rps, 1),
            "mean_ms": round(entry.avg_response_time, 1),
            "p50_ms": entry.get_response_time_percentile(0.50),
            "p95_ms": entry.get_response_time_percentile(0.95),
            "p99_ms": entry.get_response_time_percentile(0.99),
        }

    def end() -> None:
        logging.info("measured until %s", now())
        stats = environment.stats
        counted = {name: numbers(entry) for (name, _), entry in stats.entries.items()}
        counted["all"] = numbers(stats.total)
        if options.summary:
            with open(options.summary, "w") as file:
                json.dump(counted, file)
        environment.runner.quit()

    def schedule(**kwargs) -> None:
        gevent.spawn_later(options.warmup, begin)
        gevent.spawn_later(options.warmup + options.measure, end)

    environment.events.spawning_complete.add_listener(schedule)


class SignedInUser(FastHttpUser):
    # No pause: fifty users are fifty requests in flight, as in locustfile.py.
    wait_time = constant(0)

    def on_start(self) -> None:
        number = next(numbers) % ACCOUNTS
        self.base = self.environment.parsed_options.prefix
        # Each user is its own client address to the rate limiter (PULSE_NUM_PROXIES=1).
        self.visitor = {"X-Forwarded-For": f"10.0.0.{number + 1}"}
        login = self.client.post(
            "/login",
            json={"email": f"loadtest-{number:02}@example.com", "password": PASSWORD},
            headers=self.visitor,
            name="login",
        )
        token = login.json()["access_token"]
        self.headers = {**self.visitor, "Authorization": f"Bearer {token}"}
        monitors = self.client.get(
            f"{self.base}/monitors/", headers=self.headers, name="monitor list"
        ).json()
        self.monitor_ids = [monitor["id"] for monitor in monitors["results"]]

    @task(MIX["monitor list"])
    def list_monitors(self) -> None:
        self.client.get(
            f"{self.base}/monitors/", headers=self.headers, name="monitor list"
        )

    @task(MIX["uptime, 30 days"])
    def uptime(self) -> None:
        monitor_id = random.choice(self.monitor_ids)
        self.client.get(
            f"{self.base}/monitors/{monitor_id}/uptime/?days=30",
            headers=self.headers,
            name="uptime, 30 days",
        )

    @task(MIX["status page"])
    def status_page(self) -> None:
        # Public: asked for without a token, as a visitor would.
        self.client.get(f"{self.base}/status", headers=self.visitor, name="status page")
