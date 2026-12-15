"""What the purge keeps of a monitor (docs/adr/0059). New tables: the previous
release never reads them."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0034_monitor_availability_target"),
    ]

    operations = [
        migrations.CreateModel(
            name="PurgedMonitor",
            fields=[
                ("id", models.BigIntegerField(primary_key=True, serialize=False)),
                ("team_id", models.BigIntegerField(null=True)),
                ("deleted_at", models.DateTimeField()),
                ("purge_after", models.DateTimeField()),
                ("purged_at", models.DateTimeField()),
            ],
            options={
                "db_table": "purged_monitors",
            },
        ),
        migrations.CreateModel(
            name="IncidentSummary",
            fields=[
                ("id", models.BigIntegerField(primary_key=True, serialize=False)),
                ("monitor_id", models.BigIntegerField()),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("availability", "Availability"),
                            ("latency", "Latency"),
                        ],
                        max_length=32,
                    ),
                ),
                ("opened_at", models.DateTimeField()),
                ("resolved_at", models.DateTimeField()),
                (
                    "closed_reason",
                    models.CharField(
                        choices=[
                            ("recovered", "Recovered"),
                            ("monitor_deleted", "Monitor Deleted"),
                        ],
                        max_length=16,
                    ),
                ),
            ],
            options={
                "db_table": "incident_summaries",
                "indexes": [
                    models.Index(
                        fields=["resolved_at"], name="summaries_resolved_at_idx"
                    ),
                    models.Index(
                        fields=["monitor_id"], name="summaries_monitor_id_idx"
                    ),
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("kind__in", ["availability", "latency"])),
                        name="ck_incident_summary_kind",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("closed_reason__in", ["recovered", "monitor_deleted"])
                        ),
                        name="ck_incident_summary_ending",
                    ),
                ],
            },
        ),
    ]
