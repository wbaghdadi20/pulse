"""Fails when Postgres's own log keeps what a refused write held (SECURITY.md, In the
logs and in CI). CI's compose job runs it against the stack it started:

    database_log_smoke.py --url <url> --api <container> --postgres <container>

Through the API, it signs up with an email already taken and creates a monitor with a
name already taken; then it reads the Postgres container's log. Both refusals must be
there, by constraint name, without the password hash, the monitor's URL or the email.
Standard library only.
"""

import argparse
import secrets
import subprocess
import sys
import urllib.request
from typing import Any

from compat_smoke import PASSWORD, Failed, Pulse, Refused

OWNER = "log-smoke-owner@example.com"


def taken(pulse: Pulse, path: str, body: dict[str, Any]) -> None:
    try:
        pulse.call("POST", path, body)
    except Refused as answer:
        if answer.status == 409:
            return
        raise
    raise Failed(f"POST {path} was accepted, not refused with 409")


def refused_writes(pulse: Pulse, path_token: str, query_token: str) -> None:
    invitation = pulse.create_organization("log-smoke", OWNER)
    signup = {"email": OWNER, "password": PASSWORD, "invite_token": invitation}
    pulse.call("POST", "/signup", signup)
    invitation = pulse.create_organization("log-smoke-again", OWNER)
    taken(pulse, "/signup", signup | {"invite_token": invitation})

    pulse.log_in(OWNER)
    monitor = {
        "name": "taken",
        "url": f"https://api.acme.test/hook/{path_token}?key={query_token}",
        "interval_s": 3600,
        "timeout_s": 5,
        "team_id": None,
    }
    pulse.call("POST", "/t/log-smoke/monitors/", monitor)
    taken(pulse, "/t/log-smoke/monitors/", monitor)


def container_log(container: str) -> str:
    done = subprocess.run(
        ["docker", "logs", container],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=True,
    )
    return done.stdout


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", required=True)
    parser.add_argument("--api", required=True)
    parser.add_argument("--postgres", required=True)
    given = parser.parse_args(argv)

    # What a TLS proxy adds, so a production stack answers on its plain port.
    opener = urllib.request.build_opener()
    opener.addheaders = [("X-Forwarded-Proto", "https")]
    urllib.request.install_opener(opener)

    path_token, query_token = secrets.token_hex(16), secrets.token_hex(16)
    pulse = Pulse(given.url, given.url, "database log", given.api, {})
    try:
        refused_writes(pulse, path_token, query_token)
    except Failed as failure:
        print(failure, file=sys.stderr)
        return 1

    log = container_log(given.postgres)
    problems = [
        f"the log does not show the refusal by {constraint}: it proves nothing"
        for constraint in ("uq_user_email", "uq_monitor_name")
        if constraint not in log
    ]
    problems += [
        f"the log holds {what}"
        for what, value in (
            ("a password hash", "argon2"),
            ("the path of a monitor's URL", path_token),
            ("the query of a monitor's URL", query_token),
            ("an email", OWNER),
        )
        if value in log
    ]
    print(
        *(problems or ["the database's log names the refusals and holds no value"]),
        sep="\n",
    )
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
