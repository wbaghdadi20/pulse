from django.db import migrations, models


class Migration(migrations.Migration):
    """Nullable and not unique yet: Django's way to add a unique field to a table
    with rows ("Migrations that add unique fields"), filled by 0004."""

    dependencies = [
        ("orgs", "0002_public_tenant"),
    ]

    operations = [
        migrations.AddField(
            model_name="organization",
            name="public_id",
            field=models.UUIDField(editable=False, null=True),
        ),
    ]
