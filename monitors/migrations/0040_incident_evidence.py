"""What an incident opened on and what will end it (docs/adr/0004). Null on every
stored row: the previous release never recorded them, and still inserts without them."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0039_monitor_target_versions"),
    ]

    operations = [
        migrations.AddField(
            model_name="incident",
            name="error_type",
            field=models.CharField(
                blank=True,
                choices=[
                    ("timeout", "Timeout"),
                    ("connection_refused", "Connection Refused"),
                    ("dns", "Dns"),
                    ("wrong_status", "Wrong Status"),
                    ("assertion_failed", "Assertion Failed"),
                    ("blocked", "Blocked"),
                    ("tls", "Tls"),
                    ("error", "Error"),
                ],
                max_length=32,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="incident",
            name="fail_threshold",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="incident",
            name="first_failed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="incident",
            name="interval_s",
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="incident",
            name="pattern",
            field=models.CharField(
                blank=True,
                choices=[
                    ("outage", "Outage"),
                    ("repeat", "Repeat"),
                    ("intermittent", "Intermittent"),
                ],
                max_length=16,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="incident",
            name="recovery_passes",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="incident",
            name="status_code",
            field=models.PositiveSmallIntegerField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name="incident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("pattern__isnull", True),
                    ("pattern__in", ["outage", "repeat", "intermittent"]),
                    _connector="OR",
                ),
                name="ck_incident_pattern",
            ),
        ),
        migrations.AddConstraint(
            model_name="incident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("recovery_passes__isnull", True),
                    ("recovery_passes__gte", 1),
                    _connector="OR",
                ),
                name="ck_incident_recovery_passes",
            ),
        ),
    ]
