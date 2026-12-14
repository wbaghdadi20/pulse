"""How an incident ended (docs/adr/0048). Expand only: the previous release never
writes the column, so it satisfies the constraint; 0026 fills the ended ones."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0024_degraded_latency_and_latency_incidents"),
    ]

    operations = [
        migrations.AddField(
            model_name="incident",
            name="closed_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("recovered", "Recovered"),
                    ("monitor_deleted", "Monitor Deleted"),
                ],
                max_length=16,
                null=True,
            ),
        ),
        migrations.AddConstraint(
            model_name="incident",
            constraint=models.CheckConstraint(
                condition=models.Q(closed_reason__isnull=True)
                | models.Q(
                    closed_reason__in=["recovered", "monitor_deleted"],
                    resolved_at__isnull=False,
                ),
                name="ck_incident_closed_reason",
            ),
        ),
    ]
