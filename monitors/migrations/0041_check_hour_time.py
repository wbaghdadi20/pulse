"""The time an hour's checks stand for (docs/adr/0065, part 2). Expand only: the
previous release goes on writing rows without it, which stay null until the hourly
job measures or estimates them. The constraint reads each table once, under its lock."""

from django.db import migrations, models
from django.db.models import F, Q


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0040_incident_evidence"),
    ]

    operations = [
        migrations.AddField("checkhour", "judged_ms", models.IntegerField(null=True)),
        migrations.AddField("checkhour", "down_ms", models.IntegerField(null=True)),
        migrations.AddField("checkhour", "degraded_ms", models.IntegerField(null=True)),
        migrations.AddField(
            "checkhour", "maintenance_ms", models.IntegerField(null=True)
        ),
        migrations.AddField(
            "checkhour",
            "time_estimated",
            models.BooleanField(default=False, db_default=False),
        ),
        migrations.AddConstraint(
            "checkhour",
            models.CheckConstraint(
                condition=Q(
                    judged_ms__isnull=True,
                    down_ms__isnull=True,
                    degraded_ms__isnull=True,
                    maintenance_ms__isnull=True,
                )
                | Q(
                    judged_ms__isnull=False,
                    down_ms__isnull=False,
                    degraded_ms__isnull=False,
                    maintenance_ms__isnull=False,
                    down_ms__gte=0,
                    degraded_ms__gte=0,
                    maintenance_ms__gte=0,
                    judged_ms__gte=F("down_ms") + F("degraded_ms"),
                    judged_ms__lte=3_600_000 - F("maintenance_ms"),
                ),
                name="ck_check_hour_time",
            ),
        ),
    ]
