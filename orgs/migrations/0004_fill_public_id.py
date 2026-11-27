import uuid

from django.db import migrations


def fill_public_ids(apps, schema_editor):
    """Row by row: a default in the column would give every row the same one."""
    Organization = apps.get_model("orgs", "Organization")
    for org in Organization.objects.filter(public_id__isnull=True).only("pk"):
        org.public_id = uuid.uuid4()
        org.save(update_fields=["public_id"])


class Migration(migrations.Migration):
    dependencies = [
        ("orgs", "0003_organization_public_id"),
    ]

    operations = [
        migrations.RunPython(fill_public_ids, migrations.RunPython.noop),
    ]
