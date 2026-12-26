"""From which UTC day each monitor's availability target applies (docs/adr/0065). Back,
the table goes, with the history."""

from decimal import Decimal

from django.db import migrations, models

import core.db

# A target set before this applies from the next day: since when it was in force is
# not known. A deleted monitor's is kept too.
BACKFILL = """
INSERT INTO monitor_target_versions (monitor_id, effective_from, availability_target)
SELECT id, ((SELECT clock_timestamp()) AT TIME ZONE 'UTC')::date + 1,
    availability_target
FROM monitors
WHERE availability_target IS NOT NULL
"""


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0037_monitor_interval_periods"),
    ]

    operations = [
        migrations.CreateModel(
            name="MonitorTargetVersion",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("monitor_id", models.BigIntegerField()),
                ("effective_from", models.DateField()),
                (
                    "availability_target",
                    models.DecimalField(decimal_places=3, max_digits=6, null=True),
                ),
                ("set_at", models.DateTimeField(db_default=core.db.ClockTimestamp())),
            ],
            options={
                "db_table": "monitor_target_versions",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("monitor_id", "effective_from"),
                        name="uq_monitor_target_version",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(availability_target__isnull=True)
                        | models.Q(
                            availability_target__range=(
                                Decimal("90"),
                                Decimal("99.999"),
                            )
                        ),
                        name="ck_monitor_target_version_range",
                    ),
                ],
            },
        ),
        migrations.RunSQL(BACKFILL, migrations.RunSQL.noop),
    ]
