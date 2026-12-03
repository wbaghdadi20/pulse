from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently, RemoveIndexConcurrently


class Migration(migrations.Migration):
    # CONCURRENTLY cannot run inside a transaction. It builds the index without
    # blocking the workers' inserts into checks, which a plain CREATE INDEX would.
    atomic = False

    dependencies = [
        ("monitors", "0018_check_outcome"),
    ]

    operations = [
        # The new index first: there is no moment with no index on checks.
        AddIndexConcurrently(
            model_name="check",
            index=models.Index(
                fields=["monitor", "checked_at"],
                include=["outcome", "latency_ms", "during_maintenance"],
                name="checks_monitor_checked_outcome",
            ),
        ),
        RemoveIndexConcurrently(
            model_name="check",
            name="checks_monitor_checked_cover",
        ),
    ]
