"""An alert names the notification that delivers it (docs/adr/0054); its own
delivery columns leave the model. They stay in the table, with database defaults,
so the previous release still writes them and this one's inserts, which omit them,
still succeed; the next release drops them."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0035_kept_after_purge"),
        ("notifications", "0002_deliveries"),
    ]

    operations = [
        migrations.AddField(
            model_name="alert",
            name="notification",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="alerts",
                to="notifications.notification",
            ),
        ),
        migrations.AlterField(
            model_name="alert",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("sent", "Sent"),
                    ("failed", "Failed"),
                    ("skipped", "Skipped"),
                ],
                db_default="pending",
                default="pending",
                max_length=16,
            ),
        ),
        migrations.AlterField(
            model_name="alert",
            name="attempts",
            field=models.PositiveSmallIntegerField(db_default=0, default=0),
        ),
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(model_name="alert", name="status"),
                migrations.RemoveField(model_name="alert", name="attempts"),
                migrations.RemoveField(model_name="alert", name="sent_at"),
            ],
        ),
    ]
