import django.db.models.expressions
from django.db import migrations, models

from core.migration_operations import AddIndexConcurrently


class Migration(migrations.Migration):
    # CONCURRENTLY cannot run inside a transaction. deliveries grows with every
    # alert; a plain CREATE INDEX would block the producers' inserts while it builds.
    atomic = False

    dependencies = [
        ("notifications", "0002_deliveries"),
    ]

    operations = [
        AddIndexConcurrently(
            model_name="delivery",
            index=models.Index(
                django.db.models.expressions.OrderBy(
                    django.db.models.expressions.F("id"), descending=True
                ),
                condition=models.Q(("status__in", ("failed", "expired", "skipped"))),
                name="ix_delivery_not_sent",
            ),
        ),
        AddIndexConcurrently(
            model_name="delivery",
            index=models.Index(fields=["created_at"], name="ix_delivery_created"),
        ),
    ]
