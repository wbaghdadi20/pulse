"""What a purged organization keeps on its row, and the checks that keep that row
cleared and a slug ended only by its release (docs/adr/0059). Expand only: the
previous release never writes the new columns and always writes a slug and a
creation time, so its rows pass every check. The way back stops on a row that has
no slug or creation time: the previous release cannot read it."""

from django.conf import settings
from django.db import migrations, models

import orgs.slugs


class Migration(migrations.Migration):
    dependencies = [
        ("orgs", "0013_organization_deletion"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="organization",
            name="purged_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="organization",
            name="slug_held_until",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="organization",
            name="slug_released_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name="organization",
            name="created_at",
            field=models.DateTimeField(auto_now_add=True, null=True),
        ),
        migrations.AlterField(
            model_name="organization",
            name="slug",
            field=models.CharField(
                max_length=40, null=True, validators=[orgs.slugs.validate_slug]
            ),
        ),
        migrations.AddConstraint(
            model_name="organization",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("purged_at__isnull", True),
                    models.Q(
                        ("created_at__isnull", True),
                        ("delete_reason__isnull", True),
                        ("deleted_at__isnull", False),
                        ("deleted_by__isnull", True),
                        ("name", ""),
                        ("purge_after__lte", models.F("purged_at")),
                        ("slug_held_until__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="ck_organization_purged",
            ),
        ),
        migrations.AddConstraint(
            model_name="organization",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("created_at__isnull", False),
                    ("purged_at__isnull", False),
                    _connector="OR",
                ),
                name="ck_organization_created_at",
            ),
        ),
        migrations.AddConstraint(
            model_name="organization",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("slug__isnull", False), ("slug_released_at__isnull", True)
                    ),
                    models.Q(
                        ("purged_at__isnull", False),
                        ("slug__isnull", True),
                        ("slug_released_at__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="ck_organization_slug_released",
            ),
        ),
    ]
