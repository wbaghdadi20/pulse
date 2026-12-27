"""What an opening decided is kept with its alert (docs/adr/0070): why no primary
destination was told, and the backups a failure may still tell. Null for the alerts of
earlier releases, whose openings fall back to nobody."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0049_alert_routes_destinations"),
    ]

    operations = [
        migrations.AddField(
            model_name="alert",
            name="routing_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("no_matching_route", "No Matching Route"),
                    ("destination_not_usable", "Destination Not Usable"),
                    ("no_own_route", "No Own Route"),
                ],
                max_length=32,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="alert",
            name="backups",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name="alert",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("routing_reason__isnull", True),
                    (
                        "routing_reason__in",
                        ["no_matching_route", "destination_not_usable", "no_own_route"],
                    ),
                    _connector="OR",
                ),
                name="ck_alert_routing_reason",
            ),
        ),
    ]
