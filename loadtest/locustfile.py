"""The load test: what fifty people using Pulse at once ask of it. See LOADTEST.md.

From the repo root:
    locust -f loadtest/locustfile.py --headless -u 50 -r 5 -t 2m --host http://localhost:8100
"""

import itertools
import random
import time

from locust import FastHttpUser, constant, task

ACCOUNTS = 50
PASSWORD = "loadtest-only-not-a-secret"  # the one loadtest/seed.py gave every account
SLUG = "loadtest"  # the organization loadtest/seed.py puts every account in
BASE = f"/t/{SLUG}"

numbers = itertools.count()


class PulseUser(FastHttpUser):
    # No pause between requests: the next one is sent when the last one is answered.
    # Fifty users are then fifty requests in flight, and requests per second is what
    # Pulse can serve rather than how fast the users choose to click.
    wait_time = constant(0)

    def on_start(self) -> None:
        number = next(numbers) % ACCOUNTS
        # Each user is its own client address to the rate limiter (PULSE_NUM_PROXIES=1).
        self.visitor = {"X-Forwarded-For": f"10.0.0.{number + 1}"}
        self.email = f"loadtest-{number:02}@example.com"
        self.log_in()
        monitors = self.client.get(f"{BASE}/monitors/", headers=self.headers).json()
        self.monitor_ids = [monitor["id"] for monitor in monitors["results"]]

    @task(70)
    def status_page(self) -> None:
        # The status page is public: asked for without a token, as a visitor would.
        self.client.get(f"{BASE}/status", headers=self.visitor)

    def log_in(self) -> None:
        login = self.client.post(
            "/login",
            json={"email": self.email, "password": PASSWORD},
            headers=self.visitor,
        )
        self.keep(login.json())

    def keep(self, tokens: dict) -> None:
        """The tokens of a login or refresh: refreshed a minute before the access
        token expires, so a run longer than its 15 minutes keeps going."""
        self.refresh_token = tokens["refresh_token"]
        self.renew_at = time.monotonic() + tokens["expires_in"] - 60
        bearer = f"Bearer {tokens['access_token']}"
        self.headers = {**self.visitor, "Authorization": bearer}

    def signed_in(self) -> dict[str, str]:
        # One user's tasks run one after another: it refreshes one at a time.
        if time.monotonic() >= self.renew_at:
            refreshed = self.client.post(
                "/token/refresh",
                json={"refresh_token": self.refresh_token},
                headers=self.visitor,
            )
            # A refused refresh counts as a failure in the results; log in again.
            if refreshed.status_code == 200:
                self.keep(refreshed.json())
            else:
                self.log_in()
        return self.headers

    @task(20)
    def list_monitors(self) -> None:
        self.client.get(f"{BASE}/monitors/", headers=self.signed_in())

    @task(10)
    def uptime(self) -> None:
        monitor_id = random.choice(self.monitor_ids)
        self.client.get(
            f"{BASE}/monitors/{monitor_id}/uptime/?days=30",
            headers=self.signed_in(),
            name=f"{BASE}/monitors/[id]/uptime/?days=30",
        )
