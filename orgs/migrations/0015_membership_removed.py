"""An ended membership is kept, with when it ended, who ended it and whose it was. Its
user is emptied, so a release that does not know removed_at gives it no access
(docs/adr/0014), and the person can hold another. No row is ended yet: both checks
accept every stored one."""

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("orgs", "0014_organization_purge"),
        ("accounts", "0010_user_is_active"),
    ]

    operations = [
        migrations.AddField(
            model_name="membership",
            name="removed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="membership",
            name="removed_by",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="membership",
            name="former_user",
            field=models.ForeignKey(
                blank=True,
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddConstraint(
            model_name="membership",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("former_user__isnull", True), ("removed_at__isnull", True)
                )
                | models.Q(("removed_at__isnull", False), ("user__isnull", True)),
                name="ck_membership_former_user",
            ),
        ),
        migrations.AddConstraint(
            model_name="membership",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("removed_by__isnull", True),
                    ("removed_at__isnull", False),
                    _connector="OR",
                ),
                name="ck_membership_removed_by",
            ),
        ),
    ]
