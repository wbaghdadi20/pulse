"""Slow-response thresholds and the latency incident (docs/adr/0038). Undone, it
also resolves the open latency incidents: the code before it judges none, and
would show their monitors down for good."""

import django.core.validators
from django.db import migrations, models
from django.utils import timezone


def resolve_open_latency_incidents(apps, schema_editor):
    Incident = apps.get_model("monitors", "Incident")
    Incident.objects.filter(kind="latency", resolved_at__isnull=True).update(
        resolved_at=timezone.now()
    )


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0023_expected_status_classes_and_codes"),
        # The monitor's threshold falls back on its team's: both columns together.
        ("teams", "0002_team_degraded_latency_ms"),
    ]

    operations = [
        migrations.RunPython(migrations.RunPython.noop, resolve_open_latency_incidents),
        migrations.AddField(
            model_name="monitor",
            name="degraded_latency_ms",
            field=models.PositiveIntegerField(
                blank=True,
                null=True,
                validators=[
                    django.core.validators.MinValueValidator(1),
                    django.core.validators.MaxValueValidator(29999),
                ],
            ),
        ),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(degraded_latency_ms__isnull=True)
                | models.Q(
                    degraded_latency_ms__gte=1,
                    degraded_latency_ms__lt=models.F("timeout_s") * 1000,
                ),
                name="ck_monitor_degraded_below_timeout",
            ),
        ),
        migrations.AlterField(
            model_name="incident",
            name="kind",
            field=models.CharField(
                choices=[("availability", "Availability"), ("latency", "Latency")],
                default="availability",
                max_length=32,
            ),
        ),
        migrations.AddConstraint(
            model_name="incident",
            constraint=models.CheckConstraint(
                condition=models.Q(kind__in=["availability", "latency"]),
                name="ck_incident_kind",
            ),
        ),
    ]
