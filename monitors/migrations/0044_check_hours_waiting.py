from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently


class Migration(migrations.Migration):
    # CONCURRENTLY cannot run inside a transaction. The previous release serves
    # meanwhile, and its hourly job writes check_hours.
    atomic = False

    dependencies = [("monitors", "0043_folded_hours")]

    operations = [
        AddIndexConcurrently(
            model_name="checkhour",
            index=models.Index(
                fields=["hour"],
                condition=models.Q(judged_ms__isnull=True),
                name="ix_check_hour_waiting",
            ),
        ),
    ]
