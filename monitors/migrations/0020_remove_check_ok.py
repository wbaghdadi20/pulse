from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("monitors", "0019_checks_outcome_covering_index"),
    ]

    operations = [
        # Back: ok comes back empty, and 0018 fills it from the outcome.
        migrations.RemoveField(
            model_name="check",
            name="ok",
        ),
    ]
