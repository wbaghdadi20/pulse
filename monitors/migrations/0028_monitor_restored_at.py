"""When a deleted monitor was last restored (docs/adr/0048): the incident rules
count only checks made since. Nullable, so the previous release's writes are
unaffected; adding it rewrites nothing."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0027_soft_deleted_monitors"),
    ]

    operations = [
        migrations.AddField(
            model_name="monitor",
            name="restored_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
