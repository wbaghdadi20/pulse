
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0007_destination_purged"),
    ]

    operations = [
        migrations.AddField(
            model_name="destination",
            name="health_since",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="destination",
            name="last_outcome",
            field=models.CharField(
                blank=True,
                choices=[("ok", "Ok"), ("failed", "Failed")],
                db_default="",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="destination",
            name="last_outcome_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="destination",
            name="last_outcome_reason",
            field=models.CharField(blank=True, db_default="", max_length=64),
        ),
        migrations.AddField(
            model_name="destination",
            name="last_ping_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="destination",
            name="last_ping_error",
            field=models.CharField(blank=True, db_default="", max_length=255),
        ),
        migrations.AddField(
            model_name="destination",
            name="last_ping_ms",
            field=models.IntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="destination",
            name="last_ping_status_code",
            field=models.SmallIntegerField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name="destination",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("health_since__isnull", True),
                        ("last_outcome", ""),
                        ("last_outcome_at__isnull", True),
                    ),
                    models.Q(
                        ("health_since__isnull", False),
                        ("last_outcome__in", ["ok", "failed"]),
                        ("last_outcome_at__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="ck_destination_health",
            ),
        ),
    ]
