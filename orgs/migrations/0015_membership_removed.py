"""An ended membership is kept, with when it ended and who ended it, so a person can
hold several in one organization, one of them not ended. No row is ended yet: the
narrower index and the check accept every stored one. Back, the full index returns,
and fails while someone joined an organization again: unapplying is for a planned
stop, once those ended rows are dealt with."""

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
        # The new index first: no moment without one of the two.
        migrations.AddConstraint(
            model_name="membership",
            constraint=models.UniqueConstraint(
                condition=models.Q(("removed_at__isnull", True)),
                fields=("user", "organization"),
                name="uq_membership_active",
            ),
        ),
        # contract: uq_membership_active, above, refuses every duplicate the previous release can write (it never sets removed_at), and that release maps neither name
        migrations.RemoveConstraint(
            model_name="membership",
            name="uq_membership_user_organization",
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
