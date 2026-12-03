import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("monitors", "0015_monitor_interval_at_most_day"),
        ("teams", "0001_initial"),
    ]

    operations = [
        migrations.RenameField(
            model_name="monitor",
            old_name="assignee",
            new_name="contact",
        ),
        # RenameField keeps the index's old name: this gives it the name Django
        # gives an index on contact_id.
        migrations.RunSQL(
            "ALTER INDEX monitors_assignee_id_1ee1612d RENAME TO monitors_contact_id_98057c3b",
            "ALTER INDEX monitors_contact_id_98057c3b RENAME TO monitors_assignee_id_1ee1612d",
        ),
        migrations.AddField(
            model_name="monitor",
            name="team",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="monitors",
                to="teams.team",
            ),
        ),
        migrations.AddIndex(
            model_name="monitor",
            index=models.Index(fields=["team"], name="monitors_team_id_idx"),
        ),
    ]
