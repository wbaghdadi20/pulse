from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently


class Migration(migrations.Migration):
    # CONCURRENTLY cannot run inside a transaction. A plain CREATE INDEX would block
    # the hourly job of each organization while its hours are read.
    atomic = False

    dependencies = [
        ("monitors", "0041_check_hour_time"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="checkhour",
            index=models.Index(
                fields=["hour"],
                condition=models.Q(judged_ms__isnull=True),
                name="check_hours_without_time_idx",
            ),
        ),
    ]
