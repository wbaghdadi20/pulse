"""What the release drill (.github/compat_drill.sh) asks of a running Pulse in each
phase: the routes clients use, and a scheduled check recorded (docs/adr/0041).

    compat_smoke.py seed --url <url> --checked <url> --state <file> --phase <name> [--container <name>] [--catcher <url> --catcher-checked <url>]
    compat_smoke.py verify --url <url> --checked <url> --state <file> --phase <name> [--no-signup] [--container <name>] [--catcher <url> --catcher-checked <url>]

--url is where this script reaches Pulse; --checked, where Pulse's worker does.
--catcher and --catcher-checked are the same for the drill's catcher.
--container is the api container (default compat-api): where sign-up is closed
(docs/adr/0049), the organization is created there with `manage.py
create_organization`, then signed up with the owner's invitation. A release with
open sign-up is signed up as before: the answer decides, not the version.

`seed` signs up an organization, creates a team, a monitor that checks this Pulse's
own /health and one of the catcher, and waits for a scheduled check of each to be up.
`verify` reads what
earlier phases wrote (in the rolled-back phase, what the newer code wrote: a
monitor and an organization with its own monitor), writes and deletes some more,
signs up another organization, and waits for the next scheduled check of those first
two monitors to be up. Where the release has destinations (docs/adr/0054), it then makes sure the
organization has a webhook destination into the catcher, makes a monitor of a page
that answers 404, and waits for the incident its scheduled checks open to reach the
catcher as an "opened", signed with the destination's secret.

It uses only operations of the floor release (COMPAT_FLOOR in compat_baseline.py),
because both the release and the one before it must answer it: it grows only when
the floor moves. The floor release has no smoke of its own to run instead. The one
exception asks first: destinations, tried only where the route answers.

Where the server offers a second factor (docs/adr/0056), each account the drill
logs in to sets one up, as an owner must before any change; the secrets are kept
in the state file, and a later login answers the code step. A release without it
answers 404 on /me/mfa and is used as before.

Standard library only, so it runs on any runner. Any answer that is not 2xx exits
1, naming the phase, the call, its status and the start of its body.
"""

import argparse
import base64
import hashlib
import hmac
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
# PULSE_FAIL_THRESHOLD failed checks (3 by default), one every INTERVAL_S, then the
# delivery.
ALERT_WAIT_S = 90
MAX_RETRY_AFTER_S = 60
INBOX = "drill"
TOTP_STEP_S = 30


class Failed(Exception):
    pass


class Refused(Failed):
    def __init__(self, message: str, status: int, body: Any) -> None:
        super().__init__(message)
        self.status = status
        self.body = body if isinstance(body, dict) else {}
        self.code = self.body.get("code")


class Pulse:
    def __init__(
        self,
        url: str,
        checked: str,
        phase: str,
        container: str,
        factors: dict[str, dict[str, Any]],
    ) -> None:
        self.url = url.rstrip("/")
        self.checked = checked.rstrip("/")
        self.phase = phase
        self.container = container
        self.token: str | None = None
        # Each account's second factor: its secret and the last step it used.
        self.factors = factors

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
                    self.pause(
                        min(int(retry_after), MAX_RETRY_AFTER_S) + 1,
                        f"{method} {path} answered 429",
                    )
                    continue
                raise Refused(
                    f"{self.phase}: {method} {path} answered {answer.code}: "
                    f"{content[:300].decode(errors='replace')}",
                    answer.code,
                    _body(content),
                ) from None

    def log_in(self, email: str) -> None:
        """A session that has proven the account's second factor where the server
        has one: the code step for a factor set up earlier, else one set up now."""
        self.token = None
        try:
            answer = self.call("POST", "/login", {"email": email, "password": PASSWORD})
        except Refused as refused:
            if (refused.status, refused.code) != (401, "mfa_code_required"):
                raise
            answer = self.call(
                "POST",
                "/login/mfa",
                {"challenge": refused.body["challenge"], "code": self.code(email)},
            )
        self.token = answer["access_token"]
        if email not in self.factors:
            self.set_up_a_factor(email)

    def set_up_a_factor(self, email: str) -> None:
        try:
            started = self.call("POST", "/me/mfa")
        except Refused as refused:
            if refused.status != 404:
                raise
            return
        self.factors[email] = {"secret": started["secret"], "step": 0}
        self.call("POST", "/me/mfa/confirm", {"code": self.code(email)})

    def code(self, email: str) -> str:
        """The code of a step the account has not used: the server refuses a step
        twice, and takes the next one early."""
        factor = self.factors[email]
        step = max(int(time.time()) // TOTP_STEP_S, factor["step"] + 1)
        early = step * TOTP_STEP_S - TOTP_STEP_S - time.time()
        if early > 0:
            self.pause(early + 1, f"{email} used the current code")
        factor["step"] = step
        return _totp(factor["secret"], step)

    def pause(self, seconds: float, reason: str) -> None:
        print(f"{self.phase}: {reason}, waiting {seconds:.0f} s", flush=True)
        time.sleep(seconds)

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

    def create_monitor(
        self, slug: str, name: str, team_id: int, url: str | None = None
    ) -> int:
        monitor = self.call(
            "POST",
            f"/t/{slug}/monitors/",
            {
                "name": name,
                "url": url or f"{self.checked}/health",
                "interval_s": INTERVAL_S,
                "timeout_s": 5,
                "team_id": team_id,
            },
        )
        return int(monitor["id"])

    def wait_for_an_up_check(self, slug: str, monitor: int, after: float) -> None:
        """A scheduled one. A failed one does not end the wait: it may have been sent
        while its target was still starting."""
        last = "none"
        deadline = time.monotonic() + SCHEDULED_CHECK_WAIT_S
        while time.monotonic() < deadline:
            latest = self.call("GET", f"/t/{slug}/monitors/{monitor}/")["latest_check"]
            if latest and _seconds(latest["checked_at"]) > after:
                if latest["ok"]:
                    return
                last = latest["error_type"]
            time.sleep(3)
        raise Failed(
            f"{self.phase}: no scheduled check of monitor {monitor} in {slug} was up "
            f"within {SCHEDULED_CHECK_WAIT_S} s, last: {last}"
        )


def alert_reaches_the_catcher(
    pulse: Pulse, state: dict[str, Any], catcher: str, catcher_checked: str
) -> None:
    """Skipped where the release has no destinations: the route answers its owner
    404. Logged in afresh: making a destination needs a recent password."""
    pulse.log_in(OWNER)
    destination = state.get("destination")
    try:
        if destination is None:
            made = pulse.call(
                "POST",
                f"/t/{SEED}/destinations/",
                {
                    "name": "drill",
                    "type": "webhook",
                    "url": f"{catcher_checked}/hooks/{INBOX}",
                },
            )
            _put(f"{catcher}/inboxes/{INBOX}", {"secrets": [made["secret"]]})
            destination = state["destination"] = int(made["id"])
        else:
            pulse.call("GET", f"/t/{SEED}/destinations/{destination}/")
    except Refused as refused:
        if refused.status != 404:
            raise
        print(f"{pulse.phase}: no destinations in this release, no alert sent")
        return
    monitor = pulse.call(
        "POST",
        f"/t/{SEED}/monitors/",
        {
            "name": f"{pulse.phase} down",
            "url": f"{pulse.checked}/no-such-page",
            "interval_s": INTERVAL_S,
            "timeout_s": 5,
            "team_id": state["team"],
        },
    )["id"]
    deadline = time.monotonic() + ALERT_WAIT_S
    while time.monotonic() < deadline:
        bodies = [item["body"] for item in _get(f"{catcher}/?inbox={INBOX}")]
        if any(
            body.get("event") == "incident.opened" and body.get("monitor_id") == monitor
            for body in bodies
            if isinstance(body, dict)
        ):
            pulse.call("DELETE", f"/t/{SEED}/monitors/{monitor}/")
            return
        time.sleep(2)
    raise Failed(
        f"{pulse.phase}: the catcher got no incident.opened of monitor {monitor} "
        f"within {ALERT_WAIT_S} s"
    )


def _put(url: str, body: dict[str, Any]) -> None:
    request = urllib.request.Request(
        url,
        method="PUT",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10):
        pass


def _get(url: str) -> Any:
    with urllib.request.urlopen(url, timeout=10) as response:
        return json.loads(response.read())


def _body(content: bytes) -> Any:
    try:
        return json.loads(content)
    except ValueError:
        return None


def _totp(secret: str, step: int) -> str:
    """RFC 6238 with SHA-1, 6 digits: what an authenticator app shows."""
    key = base64.b32decode(secret + "=" * (-len(secret) % 8))
    digest = hmac.new(key, step.to_bytes(8, "big"), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    number = int.from_bytes(digest[offset : offset + 4], "big") & 0x7FFFFFFF
    return f"{number % 1_000_000:06d}"


def _seconds(timestamp: str) -> float:
    return datetime.fromisoformat(timestamp).timestamp()


def seed(pulse: Pulse, state: dict[str, Any], catcher_checked: str | None) -> None:
    started = time.time()
    pulse.sign_up(OWNER, SEED)
    pulse.log_in(OWNER)
    team = pulse.call("POST", f"/t/{SEED}/teams/", {"name": "ops"})
    monitor = pulse.create_monitor(SEED, "seed", int(team["id"]))
    watched = [monitor]
    if catcher_checked:
        watched.append(
            pulse.create_monitor(SEED, "catcher", int(team["id"]), catcher_checked)
        )
    for each in watched:
        pulse.wait_for_an_up_check(SEED, each, started)
    # After the wait: a release up to v0.2.0 records it, so it would end the wait.
    pulse.call("POST", f"/t/{SEED}/monitors/{monitor}/check/")
    state.update(
        team=int(team["id"]),
        seed=monitor,
        watched=watched,
        extra=None,
        phases=[pulse.phase],
    )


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
    for watched in state["watched"]:
        pulse.wait_for_an_up_check(SEED, watched, started)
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
    parser.add_argument("--catcher")
    parser.add_argument("--catcher-checked")
    arguments = parser.parse_args(argv)
    state = {} if arguments.step == "seed" else json.loads(arguments.state.read_text())
    pulse = Pulse(
        arguments.url,
        arguments.checked,
        arguments.phase,
        arguments.container,
        state.setdefault("factors", {}),
    )
    try:
        if arguments.step == "seed":
            seed(pulse, state, arguments.catcher_checked)
        else:
            verify(pulse, state, signup=arguments.signup)
            if arguments.catcher:
                alert_reaches_the_catcher(
                    pulse, state, arguments.catcher, arguments.catcher_checked
                )
    except Failed as failure:
        print(failure, file=sys.stderr)
        return 1
    arguments.state.write_text(json.dumps(state))
    print(f"{arguments.phase}: every call answered as expected")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
