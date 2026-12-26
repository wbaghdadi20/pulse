"""From which UTC day each team's availability target applies (docs/adr/0065). Back,
the table goes, with the history."""

from decimal import Decimal

from django.db import migrations, models

import core.db

# A target set before this applies from the next day: since when it was in force is
# not known.
BACKFILL = """
INSERT INTO team_target_versions (team_id, effective_from, availability_target)
SELECT id, ((SELECT clock_timestamp()) AT TIME ZONE 'UTC')::date + 1,
    availability_target
FROM teams
WHERE availability_target IS NOT NULL
"""


class Migration(migrations.Migration):
    dependencies = [
        ("teams", "0003_team_availability_target"),
    ]

    operations = [
        migrations.CreateModel(
            name="TeamTargetVersion",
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
                ("team_id", models.BigIntegerField()),
                ("effective_from", models.DateField()),
                (
                    "availability_target",
                    models.DecimalField(decimal_places=3, max_digits=6, null=True),
                ),
                ("set_at", models.DateTimeField(db_default=core.db.ClockTimestamp())),
            ],
            options={
                "db_table": "team_target_versions",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("team_id", "effective_from"),
                        name="uq_team_target_version",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(availability_target__isnull=True)
                        | models.Q(
                            availability_target__range=(
                                Decimal("90"),
                                Decimal("99.999"),
                            )
                        ),
                        name="ck_team_target_version_range",
                    ),
                ],
            },
        ),
        migrations.RunSQL(BACKFILL, migrations.RunSQL.noop),
    ]
