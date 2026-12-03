"""Refuses while a monitor of this schema has a user name or password in its URL,
which every member of the organization can read (docs/adr/0036). migrate_all checks
every organization for the same before it migrates any (orgs/preflight.py); this is
the refusal in one schema, for a migration run without it."""

from urllib.parse import urlsplit

from django.db import migrations


# As it was when this ran; monitors.preflight keeps the same for the preflight.
def holds_credentials(url):
    try:
        return "@" in urlsplit(url).netloc
    except ValueError:
        return "@" in url


def refuse_credentials_in_urls(apps, schema_editor):
    Monitor = apps.get_model("monitors", "Monitor")
    with_at = Monitor.objects.filter(url__contains="@").order_by("pk")
    refused = [pk for pk, url in with_at.values_list("pk", "url") if holds_credentials(url)]
    if refused:
        schema = schema_editor.connection.schema_name
        monitors = ", ".join(f"monitor {pk}" for pk in refused)
        raise RuntimeError(
            f"{schema}: {monitors}: a user name or password in its URL, which every"
            " member of the organization can read. Change or delete each with the"
            " version that is running, then migrate again (README, Troubleshooting)."
        )


class Migration(migrations.Migration):

    dependencies = [
        ("monitors", "0016_monitor_team_and_contact"),
    ]

    operations = [
        migrations.RunPython(refuse_credentials_in_urls, migrations.RunPython.noop),
    ]
