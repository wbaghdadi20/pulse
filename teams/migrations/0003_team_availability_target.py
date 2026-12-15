"""A team's availability target (docs/adr/0060). Nullable with no default: the
previous release's INSERTs leave it null, and every existing row passes the check."""

from decimal import Decimal

import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("teams", "0002_team_degraded_latency_ms"),
    ]

    operations = [
        migrations.AddField(
            model_name="team",
            name="availability_target",
            field=models.DecimalField(
                blank=True,
                decimal_places=3,
                max_digits=6,
                null=True,
                validators=[
                    django.core.validators.MinValueValidator(Decimal("90")),
                    django.core.validators.MaxValueValidator(Decimal("99.999")),
                ],
            ),
        ),
        migrations.AddConstraint(
            model_name="team",
            constraint=models.CheckConstraint(
                condition=models.Q(availability_target__isnull=True)
                | models.Q(
                    availability_target__range=(Decimal("90"), Decimal("99.999"))
                ),
                name="ck_team_availability_target_range",
            ),
        ),
    ]
