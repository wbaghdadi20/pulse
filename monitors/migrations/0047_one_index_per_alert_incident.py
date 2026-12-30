import django.db.models.deletion
from django.db import migrations, models

from core.migration_operations import RemoveForeignKeyIndexConcurrently


class Migration(migrations.Migration):
    atomic = False  # CONCURRENTLY cannot run inside a transaction.

    dependencies = [
        ("monitors", "0046_incidents_last_ended_index"),
    ]

    operations = [
        RemoveForeignKeyIndexConcurrently(
            model_name="alert",
            name="incident",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="alerts",
                to="monitors.incident",
            ),
        ),
    ]
