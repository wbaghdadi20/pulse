"""Typed into `manage.py shell` by CI: the status pages of .github/slow_client_smoke.py,
of about 1 MB and 2.8 MB. Their monitors' first check is due in a day."""

from datetime import timedelta

from django.utils.timezone import now

from monitors.models import Monitor
from orgs.models import Organization

for slug, monitors in (("slow-clients", 3500), ("too-large", 9000)):
    with Organization.objects.get(slug=slug):
        Monitor.objects.bulk_create(
            Monitor(
                name=f"{number:04} {'x' * 90}",
                url="https://example.com/",
                interval_s=86_400,
                timeout_s=5,
                is_public=True,
                public_since=now(),
                next_check_at=now() + timedelta(days=1),
            )
            for number in range(monitors)
        )
