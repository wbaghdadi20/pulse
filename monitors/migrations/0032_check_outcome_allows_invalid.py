from django.db import migrations, models

# ck_check_outcome is swapped in two statements: a plain AddConstraint would scan
# every raw check under ACCESS EXCLUSIVE, holding up the previous release's checks.
# NOT VALID takes that lock only for the swap; VALIDATE then scans under SHARE UPDATE
# EXCLUSIVE, which lets inserts through. Hence atomic = False: inside one
# transaction the first lock would be held through the scan. Each statement can
# run again after a stop on either one (a lock not granted in time, a stopped
# scan): this migration holds nothing else.
ALLOW_INVALID = """
    ALTER TABLE checks
        DROP CONSTRAINT ck_check_outcome,
        ADD CONSTRAINT ck_check_outcome
            CHECK (outcome IN ('up', 'degraded', 'down', 'invalid')) NOT VALID
"""
VALIDATE = "ALTER TABLE checks VALIDATE CONSTRAINT ck_check_outcome"
# Going back: released code never writes 'invalid' before the release after this
# one (docs/adr/0057), so no row has it. If one did, NOT VALID leaves it in place
# and the previous release would read it as a passing check.
REFUSE_INVALID = """
    ALTER TABLE checks
        DROP CONSTRAINT ck_check_outcome,
        ADD CONSTRAINT ck_check_outcome
            CHECK (outcome IN ('up', 'degraded', 'down')) NOT VALID
"""


class Migration(migrations.Migration):
    atomic = False

    dependencies = [
        ("monitors", "0031_invalid_check_outcome"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveConstraint(
                    model_name="check",
                    name="ck_check_outcome",
                ),
                migrations.AddConstraint(
                    model_name="check",
                    constraint=models.CheckConstraint(
                        condition=models.Q(
                            ("outcome__in", ["up", "degraded", "down", "invalid"])
                        ),
                        name="ck_check_outcome",
                    ),
                ),
            ],
            database_operations=[
                migrations.RunSQL(ALLOW_INVALID, REFUSE_INVALID),
                migrations.RunSQL(VALIDATE, migrations.RunSQL.noop),
            ],
        ),
    ]
