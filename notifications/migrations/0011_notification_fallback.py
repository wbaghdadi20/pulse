"""When an opening's fallback was decided, and why it told nobody (docs/adr/0070). The
column of deliveries is a migration of its own: each locks one table the previous
release writes."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0010_destination_needs_route"),
    ]

    operations = [
        migrations.AddField(
            model_name="notification",
            name="fallback_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="notification",
            name="fallback_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("no_matching_route", "No Matching Route"),
                    ("destination_not_usable", "Destination Not Usable"),
                    ("too_old", "Too Old"),
                ],
                db_default="",
                max_length=32,
            ),
        ),
        migrations.AddConstraint(
            model_name="notification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("fallback_reason", ""),
                    models.Q(
                        ("fallback_at__isnull", False),
                        (
                            "fallback_reason__in",
                            ["no_matching_route", "destination_not_usable", "too_old"],
                        ),
                    ),
                    _connector="OR",
                ),
                name="ck_notification_fallback_reason",
            ),
        ),
    ]
