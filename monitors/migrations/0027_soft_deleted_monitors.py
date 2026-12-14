"""Soft-deleted monitors (docs/adr/0048): when a monitor was deleted and until when
it can be restored, and a name unique among live monitors only. Back, the full
unique index returns, and fails while a deleted monitor shares its name with
another: rename the deleted one first."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0026_incident_closed_reason_backfill"),
    ]

    operations = [
        migrations.AddField(
            model_name="monitor",
            name="deleted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="monitor",
            name="purge_after",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.CheckConstraint(
                condition=models.Q(deleted_at__isnull=True, purge_after__isnull=True)
                | models.Q(deleted_at__isnull=False, purge_after__isnull=False),
                name="ck_monitor_deleted",
            ),
        ),
        # contract: replaced in this migration by a partial index of the same name; the previous release maps the same name to 409 and still finds every live duplicate
        migrations.RemoveConstraint(
            model_name="monitor",
            name="uq_monitor_name",
        ),
        migrations.AddConstraint(
            model_name="monitor",
            constraint=models.UniqueConstraint(
                condition=models.Q(deleted_at__isnull=True),
                fields=("name",),
                name="uq_monitor_name",
            ),
        ),
        migrations.AlterField(
            model_name="alert",
            name="kind",
            field=models.CharField(
                choices=[
                    ("opened", "Opened"),
                    ("resolved", "Resolved"),
                    ("closed", "Closed"),
                ],
                max_length=16,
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
                default="pending",
                max_length=16,
            ),
        ),
    ]
