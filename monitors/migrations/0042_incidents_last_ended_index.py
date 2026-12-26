import django.db.models.deletion
from django.db import migrations, models

from core.migration_operations import (
    AddIndexConcurrently,
    RemoveForeignKeyIndexConcurrently,
)


class Migration(migrations.Migration):
    # CONCURRENTLY cannot run inside a transaction. A plain CREATE INDEX would keep
    # incidents from opening and ending while it builds.
    atomic = False

    dependencies = [
        ("monitors", "0041_check_hour_time"),
    ]

    operations = [
        # The new index first: it also serves the foreign key, whose own goes next.
        AddIndexConcurrently(
            model_name="incident",
            index=models.Index(
                fields=["monitor", "kind", "resolved_at"],
                name="incidents_last_ended_idx",
            ),
        ),
        RemoveForeignKeyIndexConcurrently(
            model_name="incident",
            name="monitor",
            field=models.ForeignKey(
                db_index=False,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="incidents",
                to="monitors.monitor",
            ),
        ),
    ]
