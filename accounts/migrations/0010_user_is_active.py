"""Whether an operator deactivated the account. Expand only: the previous release
does not read it: a deactivation erases the password too, which that release checks."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0009_mfa_replaced"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="is_active",
            field=models.BooleanField(db_default=True, default=True),
        ),
    ]
