"""The slot a check holds, and how late it started (docs/adr/0069). Null on every stored
row: no check is running for the new claim. The previous release ignores both."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0045_coverage_line"),
    ]

    operations = [
        migrations.AddField(
            model_name="monitor",
            name="check_held_until",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="monitor",
            name="check_lateness",
            field=models.DurationField(blank=True, null=True),
        ),
    ]
