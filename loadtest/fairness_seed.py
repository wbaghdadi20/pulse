"""Seeds the fairness load test, through `manage.py shell` (loadtest/fairness.py runs
it once for each commit): 100 organizations of 20 monitors, and one, `noisy`, of 200.
Each has a webhook destination, `noisy` two. Which monitors run, and what they check,
is each run's own (fairness.py, SCENARIOS)."""

from django.conf import settings
from django.utils import timezone

from accounts.models import User
from apikeys import keys
from apikeys.models import ApiKey
from monitors.models import NEVER_DUE, Monitor
from notifications.models import Destination, DestinationType, Scope
from notifications.secrets import seal_credentials
from orgs.members import add_member
from orgs.models import Membership
from orgs.services import create_organization

assert settings.DATABASES["default"]["NAME"].startswith("seeded_")

owner = User.objects.create(email="fairness-owner@example.com", password="!")
for slug, monitors, destinations in [
    *((f"org-{n:03}", 20, 1) for n in range(100)),
    ("noisy", 200, 2),
]:
    org = create_organization(slug, slug, by="loadtest")
    member = add_member(org, owner, Membership.Role.OWNER)
    with org:
        Monitor.objects.bulk_create(
            Monitor(
                name=f"service-{n}",
                url="http://targets:8000/fast",
                timeout_s=10,
                interval_s=30,
                next_check_at=NEVER_DUE,
            )
            for n in range(monitors)
        )
        for n in range(destinations):
            destination = Destination(
                scope=Scope.ORGANIZATION,
                name=f"hook-{n}",
                type=DestinationType.WEBHOOK,
                config={"url": "http://targets:8000/…"},
                secret_created_at=timezone.now(),
            )
            url = f"http://targets:8000/hooks/{slug}/{n}"
            seal_credentials(destination, {"url": url, "secret": "whsec_loadtest"})
            destination.save()
        secret = keys.generate()
        ApiKey.objects.create(
            name="loadtest",
            prefix=keys.prefix_of(secret),
            key_hash=keys.hash_of(secret),
            role="admin",
            created_by=member,
            created_at=timezone.now(),
        )
        print("KEY", slug, secret)
