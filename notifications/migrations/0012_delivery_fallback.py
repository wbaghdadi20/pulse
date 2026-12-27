from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("notifications", "0011_notification_fallback"),
    ]

    operations = [
        migrations.AddField(
            model_name="delivery",
            name="fallback",
            field=models.BooleanField(db_default=False),
        ),
    ]
