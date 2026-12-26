"""Days by time (docs/adr/0065, part 2): what a day keeps of its time replaces its count
of clock hours. No release has check_days, so its rows are converted here at once: an
hour becomes 60 minutes, shared by the day's checks, and the day is marked as
estimated. The way back rounds to whole hours."""

from django.db import migrations, models
from django.db.models import F, Q

MS = ["eligible_ms", "maintenance_ms", "judged_ms", "degraded_ms", "down_ms"]
HOURS = ["hours_counted", "hours_maintenance", "hours_covered"]

FROM_HOURS = """
UPDATE check_days
SET eligible_ms = hours_counted * 3600000,
    maintenance_ms = hours_maintenance * 3600000,
    judged_ms = hours_covered * 3600000,
    degraded_ms = coalesce(
        hours_covered * 3600000::bigint * (degraded - maintenance_degraded)
            / nullif(checks - maintenance_checks, 0), 0),
    down_ms = coalesce(
        hours_covered * 3600000::bigint * (failures - maintenance_failures)
            / nullif(checks - maintenance_checks, 0), 0),
    checks_due = checks + invalid_checks,
    time_estimated = true
"""
TO_HOURS = """
UPDATE check_days
SET hours_counted = round(eligible_ms / 3600000.0),
    hours_maintenance = round(maintenance_ms / 3600000.0),
    hours_covered = round(judged_ms / 3600000.0)
"""


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0041_check_hour_time"),
    ]

    operations = [
        *(
            migrations.AddField("checkday", name, models.IntegerField(null=True))
            for name in [*MS, "checks_due"]
        ),
        migrations.AddField(
            "checkday",
            "time_estimated",
            models.BooleanField(default=False, db_default=False),
        ),
        # Nullable first, so that the way back adds them empty before TO_HOURS runs.
        *(
            migrations.AlterField(
                "checkday", name, models.PositiveSmallIntegerField(null=True)
            )
            for name in HOURS
        ),
        migrations.RunSQL(FROM_HOURS, TO_HOURS),
        *(
            migrations.AlterField("checkday", name, models.IntegerField())
            for name in [*MS, "checks_due"]
        ),
        *(
            # contract: check_days is in no release
            migrations.RemoveField("checkday", name)
            for name in HOURS
        ),
        migrations.AddConstraint(
            "checkday",
            models.CheckConstraint(
                condition=Q(
                    maintenance_ms__gte=0,
                    degraded_ms__gte=0,
                    down_ms__gte=0,
                    checks_due__gte=0,
                    judged_ms__gte=F("down_ms") + F("degraded_ms"),
                    eligible_ms__gte=F("judged_ms"),
                    eligible_ms__lte=86_400_000 - F("maintenance_ms"),
                ),
                name="ck_check_day_time",
            ),
        ),
    ]
