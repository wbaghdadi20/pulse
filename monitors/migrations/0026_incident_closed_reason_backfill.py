"""Every incident ended so far recovered: nothing else ended one before 0025. In
batches, each its own transaction, so the previous release, still writing
incidents, waits on one batch's rows at most. Rerun after a failure, it carries on
from the rows still without a reason."""

from django.db import migrations, transaction

BATCH = 1000


def recovered(apps, schema_editor):
    connection = schema_editor.connection
    total, after = 0, 0
    while True:
        with transaction.atomic(using=connection.alias), connection.cursor() as cursor:
            cursor.execute(
                "UPDATE incidents SET closed_reason = 'recovered' WHERE id IN ("
                " SELECT id FROM incidents WHERE id > %s"
                " AND resolved_at IS NOT NULL AND closed_reason IS NULL"
                " ORDER BY id LIMIT %s) RETURNING id",
                [after, BATCH],
            )
            done = [pk for (pk,) in cursor.fetchall()]
        if not done:
            break
        total += len(done)
        after = max(done)
    if total:
        print()  # migrate has not ended its "Applying ..." line
        print(f"{connection.schema_name}: {total} ended incidents set to recovered")


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("monitors", "0025_incident_closed_reason"),
    ]

    operations = [
        migrations.RunPython(recovered, migrations.RunPython.noop, elidable=True),
    ]
