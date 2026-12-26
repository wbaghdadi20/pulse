"""Each stored day keeps the coverage it requires (docs/adr/0065, part 4). Days stored
before get the setting's default."""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('monitors', '0044_check_hours_waiting'),
    ]

    operations = [
        migrations.AddField(
            model_name='checkday',
            name='coverage_line',
            field=models.PositiveSmallIntegerField(db_default=90, default=90),
        ),
        migrations.AddConstraint(
            model_name='checkday',
            constraint=models.CheckConstraint(condition=models.Q(('coverage_line__gte', 50), ('coverage_line__lte', 100)), name='ck_check_day_coverage_line'),
        ),
    ]
