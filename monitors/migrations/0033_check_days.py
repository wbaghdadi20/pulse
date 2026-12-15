"""Each monitor's daily figures, kept PULSE_DAILY_ROLLUP_DAYS days (docs/adr/0055).
A new table: the previous release never reads it."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0032_check_outcome_allows_invalid"),
    ]

    operations = [
        migrations.CreateModel(
            name="CheckDay",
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
                ("team_id", models.BigIntegerField(null=True)),
                ("day", models.DateField()),
                ("checks", models.PositiveIntegerField()),
                ("failures", models.PositiveIntegerField()),
                ("degraded", models.PositiveIntegerField()),
                ("maintenance_checks", models.PositiveIntegerField()),
                ("maintenance_failures", models.PositiveIntegerField()),
                ("maintenance_degraded", models.PositiveIntegerField()),
                (
                    "invalid_checks",
                    models.PositiveIntegerField(db_default=0, default=0),
                ),
                ("hours_counted", models.PositiveSmallIntegerField()),
                ("hours_maintenance", models.PositiveSmallIntegerField()),
                ("hours_covered", models.PositiveSmallIntegerField()),
                ("latency_buckets", models.JSONField(db_default={}, default=dict)),
                (
                    "passing_latency_buckets",
                    models.JSONField(db_default={}, default=dict),
                ),
                ("status_counts", models.JSONField(db_default={}, default=dict)),
                ("error_counts", models.JSONField(db_default={}, default=dict)),
            ],
            options={
                "db_table": "check_days",
                "indexes": [models.Index(fields=["day"], name="check_days_day_idx")],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("monitor_id", "day", "team_id"),
                        name="uq_check_day",
                        nulls_distinct=False,
                    )
                ],
            },
        ),
    ]
