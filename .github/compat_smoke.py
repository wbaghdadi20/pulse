"""What the release drill (.github/compat_drill.sh) asks of a running Pulse in each
phase: the routes clients use, and a scheduled check recorded (docs/adr/0041).

    compat_smoke.py seed --url <url> --checked <url> --state <file> --phase <name> [--container <name>]
    compat_smoke.py verify --url <url> --checked <url> --state <file> --phase <name> [--no-signup] [--container <name>]

--url is where this script reaches Pulse; --checked, where Pulse's worker does.
--container is the api container (default compat-api): where sign-up is closed
(docs/adr/0049), the organization is created there with `manage.py
create_organization`, then signed up with the owner's invitation. A release with
open sign-up is signed up as before: the answer decides, not the version.

`seed` signs up an organization, creates a team and a monitor that checks this
Pulse's own /health, and waits for a scheduled check of it. `verify` reads what
earlier phases wrote (in the rolled-back phase, what the newer code wrote: a
monitor and an organization with its own monitor), writes and deletes some more,
signs up another organization, and waits for the next scheduled check of the first
monitor.

It uses only operations of the floor release (COMPAT_FLOOR in compat_baseline.py),
because both the release and the one before it must answer it: it grows only when
the floor moves. The floor release has no smoke of its own to run instead.

Standard library only, so it runs on any runner. Any answer that is not 2xx exits
1, naming the phase, the call, its status and the start of its body.
"""

import argparse
import json
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

PASSWORD = "a long passphrase for the drill"
OWNER = "owner@example.com"
SEED = "compat-seed"
INTERVAL_S = 10
SCHEDULED_CHECK_WAIT_S = 90
MAX_RETRY_AFTER_S = 60


class Failed(Exception):
    pass


class Refused(Failed):
    def __init__(self, message: str, status: int, code: str | None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class Pulse:
    def __init__(self, url: str, checked: str, phase: str, container: str) -> None:
        self.url = url.rstrip("/")
        self.checked = checked.rstrip("/")
        self.phase = phase
        self.container = container
        self.token: str | None = None

    def call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        """The answer's JSON (None when empty). A 429 is waited out as Retry-After says."""
        while True:
            request = urllib.request.Request(
                self.url + path,
                method=method,
                data=None if body is None else json.dumps(body).encode(),
                headers={"Content-Type": "application/json"},
            )
            if self.token is not None:
                request.add_header("Authorization", f"Bearer {self.token}")
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    content = response.read()
                return json.loads(content) if content else None
            except urllib.error.HTTPError as answer:
                content = answer.read()
                retry_after = answer.headers.get("Retry-After", "")
                if answer.code == 429 and retry_after.isdigit():
                    time.sleep(min(int(retry_after), MAX_RETRY_AFTER_S) + 1)
                    continue
                raise Refused(
                    f"{self.phase}: {method} {path} answered {answer.code}: "
                    f"{content[:300].decode(errors='replace')}",
                    answer.code,
                    _code(content),
                ) from None

    def log_in(self, email: str) -> None:
        self.token = None
        answer = self.call("POST", "/login", {"email": email, "password": PASSWORD})
        self.token = answer["access_token"]

    def sign_up(self, email: str, slug: str) -> None:
        self.token = None
        try:
            self.call(
                "POST",
                "/signup",
                {
                    "email": email,
                    "password": PASSWORD,
                    "organization_name": slug,
                    "slug": slug,
                },
            )
        except Refused as refused:
            if (refused.status, refused.code) != (403, "signup_closed"):
                raise
            token = self.create_organization(slug, email)
            self.call(
                "POST",
                "/signup",
                {"email": email, "password": PASSWORD, "invite_token": token},
            )

    def create_organization(self, slug: str, owner: str) -> str:
        """The owner's invitation token: the command's last line."""
        command = [
            "docker",
            "exec",
            self.container,
            "python",
            "manage.py",
            "create_organization",
            slug,
            "--name",
            slug,
            "--owner",
            owner,
            "--operator",
            "compat-drill",
            "--ran-by",
            "compat-drill",
        ]
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            raise Failed(
                f"{self.phase}: create_organization {slug} exited "
                f"{done.returncode}: {done.stderr[-300:]}"
            )
        return done.stdout.strip().splitlines()[-1]

    def create_monitor(self, slug: str, name: str, team_id: int) -> int:
        monitor = self.call(
            "POST",
            f"/t/{slug}/monitors/",
            {
                "name": name,
                "url": f"{self.checked}/health",
                "interval_s": INTERVAL_S,
                "timeout_s": 5,
                "team_id": team_id,
            },
        )
        return int(monitor["id"])

    def wait_for_a_scheduled_check(self, slug: str, monitor: int, after: float) -> None:
        deadline = time.monotonic() + SCHEDULED_CHECK_WAIT_S
        while time.monotonic() < deadline:
            latest = self.call("GET", f"/t/{slug}/monitors/{monitor}/")["latest_check"]
            if latest and _seconds(latest["checked_at"]) > after:
                return
            time.sleep(3)
        raise Failed(
            f"{self.phase}: no scheduled check of monitor {monitor} in {slug} within "
            f"{SCHEDULED_CHECK_WAIT_S} s"
        )


def _code(content: bytes) -> str | None:
    try:
        body = json.loads(content)
    except ValueError:
        return None
    return body.get("code") if isinstance(body, dict) else None


def _seconds(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp).timestamp()


def seed(pulse: Pulse, state: dict[str, Any]) -> None:
    started = time.time()
    pulse.sign_up(OWNER, SEED)
    pulse.log_in(OWNER)
    team = pulse.call("POST", f"/t/{SEED}/teams/", {"name": "ops"})
    monitor = pulse.create_monitor(SEED, "seed", int(team["id"]))
    pulse.call("POST", f"/t/{SEED}/monitors/{monitor}/check/")
    pulse.wait_for_a_scheduled_check(SEED, monitor, started)
    state.update(team=int(team["id"]), seed=monitor, extra=None, phases=[pulse.phase])


def verify(pulse: Pulse, state: dict[str, Any], *, signup: bool) -> None:
    started = time.time()
    pulse.log_in(OWNER)
    for monitor in (state["seed"], state["extra"]):
        if monitor is not None:
            pulse.call("GET", f"/t/{SEED}/monitors/{monitor}/")
            pulse.call("GET", f"/t/{SEED}/monitors/{monitor}/uptime/")
    pulse.token = None
    pulse.call("GET", f"/t/{SEED}/status")
    pulse.log_in(OWNER)
    pulse.call("GET", f"/t/{SEED}/teams/{state['team']}/")
    extra = pulse.create_monitor(SEED, pulse.phase, state["team"])
    pulse.call(
        "PATCH", f"/t/{SEED}/monitors/{extra}/", {"name": f"{pulse.phase} renamed"}
    )
    pulse.call("POST", f"/t/{SEED}/monitors/{extra}/check/")
    listed = pulse.call("GET", f"/t/{SEED}/monitors/?limit=100")["results"]
    expected = {state["seed"], extra} | ({state["extra"]} - {None})
    if not expected <= {monitor["id"] for monitor in listed}:
        raise Failed(
            f"{pulse.phase}: the monitor list lacks some of {sorted(expected)}"
        )
    pulse.wait_for_a_scheduled_check(SEED, state["seed"], started)
    if state["extra"] is not None:
        pulse.call("DELETE", f"/t/{SEED}/monitors/{state['extra']}/")
    # Organizations an earlier phase signed up, the newer code's included: this
    # phase's code reads what that code wrote.
    organizations = state.get("organizations", [])
    for slug, monitor in organizations:
        pulse.log_in(f"{slug}@example.com")
        pulse.call("GET", f"/t/{slug}/")
        pulse.call("GET", f"/t/{slug}/monitors/{monitor}/")
        pulse.call("GET", f"/t/{slug}/monitors/?limit=100")
    if signup:
        slug = f"compat-{pulse.phase}"
        owner = f"{slug}@example.com"
        pulse.sign_up(owner, slug)
        pulse.log_in(owner)
        team = pulse.call("POST", f"/t/{slug}/teams/", {"name": "ops"})
        organizations = [
            *organizations,
            (slug, pulse.create_monitor(slug, "first", int(team["id"]))),
        ]
    state.update(
        extra=extra,
        organizations=organizations,
        phases=[*state["phases"], pulse.phase],
    )


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("step", choices=["seed", "verify"])
    parser.add_argument("--url", required=True)
    parser.add_argument("--checked", required=True)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--phase", required=True)
    parser.add_argument("--no-signup", action="store_false", dest="signup")
    parser.add_argument("--container", default="compat-api")
    arguments = parser.parse_args(argv)
    pulse = Pulse(
        arguments.url, arguments.checked, arguments.phase, arguments.container
    )
    state = {} if arguments.step == "seed" else json.loads(arguments.state.read_text())
    try:
        if arguments.step == "seed":
            seed(pulse, state)
        else:
            verify(pulse, state, signup=arguments.signup)
    except Failed as failure:
        print(failure, file=sys.stderr)
        return 1
    arguments.state.write_text(json.dumps(state))
    print(f"{arguments.phase}: every call answered as expected")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
