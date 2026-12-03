from django.db import migrations, models

OUTCOMES = [("up", "Up"), ("degraded", "Degraded"), ("down", "Down")]


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0017_no_credentials_in_urls"),
    ]

    operations = [
        # First, so code that no longer writes ok can save checks from here on;
        # 0020 drops it.
        migrations.AlterField(
            model_name="check",
            name="ok",
            field=models.BooleanField(null=True),
        ),
        # Every check is up at once without a row rewritten (Postgres keeps such a
        # default aside); only the failed ones are written, then the default goes.
        migrations.AddField(
            model_name="check",
            name="outcome",
            field=models.CharField(choices=OUTCOMES, max_length=16, db_default="up"),
        ),
        # Back: the checks saved without ok get it from their outcome, before ok is
        # NOT NULL again.
        migrations.RunSQL(
            "UPDATE checks SET outcome = 'down' WHERE NOT ok",
            "UPDATE checks SET ok = outcome <> 'down' WHERE ok IS NULL",
        ),
        migrations.AlterField(
            model_name="check",
            name="outcome",
            field=models.CharField(choices=OUTCOMES, max_length=16),
        ),
        migrations.AddConstraint(
            model_name="check",
            constraint=models.CheckConstraint(
                condition=models.Q(outcome__in=["up", "degraded", "down"]),
                name="ck_check_outcome",
            ),
        ),
        migrations.AddConstraint(
            model_name="check",
            constraint=models.CheckConstraint(
                condition=models.Q(status_code__isnull=True)
                | models.Q(status_code__gte=100, status_code__lte=999),
                name="ck_check_status_code",
            ),
        ),
        # Windows before this were never recorded: every check saved so far is false.
        migrations.AddField(
            model_name="check",
            name="during_maintenance",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="checkhour",
            name="degraded",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="checkhour",
            name="maintenance_checks",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="checkhour",
            name="maintenance_failures",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="checkhour",
            name="maintenance_degraded",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="monitor",
            name="maintenance_started_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        # A window open now starts now: when it began was never stored.
        migrations.RunSQL(
            "UPDATE monitors SET maintenance_started_at = now() "
            "WHERE maintenance_until > now()",
            migrations.RunSQL.noop,
        ),
    ]
