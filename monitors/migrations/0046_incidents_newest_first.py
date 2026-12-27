from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently


class Migration(migrations.Migration):
    # CONCURRENTLY cannot run inside a transaction. A plain CREATE INDEX would keep
    # incidents from opening and ending while it builds.
    atomic = False

    dependencies = [("monitors", "0045_coverage_line")]

    operations = [
        AddIndexConcurrently(
            model_name="incident",
            index=models.Index(
                fields=["monitor", "id"], name="ix_incident_monitor_id"
            ),
        ),
    ]
