"""When a failing destination's next retry may start (docs/adr/0054). Nullable: the
previous release neither writes nor reads it."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0009_no_url_fingerprint"),
    ]

    operations = [
        migrations.AddField(
            model_name="destination",
            name="retries_from",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
