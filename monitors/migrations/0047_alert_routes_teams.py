"""The foreign key of alert routes to teams: see 0046."""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0046_alert_routes"),
    ]

    operations = [
        migrations.AlterField(
            model_name="alertroute",
            name="team",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="teams.team",
            ),
        ),
    ]
