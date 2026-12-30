import django.db.models.deletion
from django.db import migrations, models

from core.migration_operations import RemoveForeignKeyIndexConcurrently


class Migration(migrations.Migration):
    atomic = False  # CONCURRENTLY cannot run inside a transaction.

    dependencies = [
        ("notifications", "0009_no_url_fingerprint"),
    ]

    operations = [
        RemoveForeignKeyIndexConcurrently(
            model_name="delivery",
            name="destination",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="deliveries",
                to="notifications.destination",
            ),
        ),
        RemoveForeignKeyIndexConcurrently(
            model_name="delivery",
            name="notification",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="deliveries",
                to="notifications.notification",
            ),
        ),
        RemoveForeignKeyIndexConcurrently(
            model_name="deliveryattempt",
            name="delivery",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="attempt_rows",
                to="notifications.delivery",
            ),
        ),
    ]
