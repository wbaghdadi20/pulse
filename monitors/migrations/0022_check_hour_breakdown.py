from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0021_monitor_public_since"),
    ]

    # Hours rolled up before get {}: a constant default, so no row is rewritten.
    operations = [
        migrations.AddField(
            model_name="checkhour",
            name="passing_latency_buckets",
            field=models.JSONField(db_default={}, default=dict),
        ),
        migrations.AddField(
            model_name="checkhour",
            name="status_counts",
            field=models.JSONField(db_default={}, default=dict),
        ),
        migrations.AddField(
            model_name="checkhour",
            name="error_counts",
            field=models.JSONField(db_default={}, default=dict),
        ),
    ]
