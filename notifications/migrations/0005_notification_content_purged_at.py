from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0003_delivery_log_indexes"),
    ]

    operations = [
        migrations.AddField(
            model_name="notification",
            name="content_purged_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
