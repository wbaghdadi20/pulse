"""Every organization's schema renamed from its slug to its id: org_acme_eu becomes
org_17. Run with every process stopped (README, Troubleshooting; docs/adr/0033)."""

from django.db import migrations, models
from django.db.models.functions import Cast, Concat
from psycopg import sql

# As they were when this ran; not imported from orgs, which may change.
PREFIX = "org_"
PUBLIC = "public"


def by_slug(slug):
    return PREFIX + slug.replace("-", "_")


def by_id(organization_id):
    return f"{PREFIX}{organization_id}"


# ALTER SCHEMA changes one catalog row: tables, indexes, sequences, constraints,
# views and column defaults point at the schema by its oid and follow it. Text does
# not: a function body or setting, or a role's or database's setting, naming the
# old name would still name it afterwards.
_NAMED_IN_TEXT = """
SELECT 'function ' || p.pronamespace::regnamespace::text || '.' || p.proname
    || '(' || pg_get_function_identity_arguments(p.oid) || ')'
FROM pg_proc p
WHERE p.prosrc ~* %(word)s
    OR coalesce(array_to_string(p.proconfig, ' '), '') ~* %(word)s
UNION ALL
SELECT 'setting of role ' || coalesce(r.rolname, 'any') || ' in database '
    || coalesce(d.datname, 'any')
FROM pg_db_role_setting s
LEFT JOIN pg_roles r ON r.oid = s.setrole
LEFT JOIN pg_database d ON d.oid = s.setdatabase
WHERE array_to_string(s.setconfig, ' ') ~* %(word)s
    -- Shared by every database of the server: this one's, and those for all.
    AND s.setdatabase IN (0, (SELECT oid FROM pg_database WHERE datname = current_database()))
"""


# Only sessions that hold a connection now: a process between two requests or
# tasks holds none, so this backs up "every process stopped" without proving it.
_OTHER_SESSIONS = """
SELECT coalesce(nullif(application_name, ''), 'a client') || ' from '
    || coalesce(client_addr::text, 'the local socket')
FROM pg_stat_activity
WHERE datname = current_database() AND pid <> pg_backend_pid()
    AND backend_type = 'client backend'
"""


def refuse_other_sessions(cursor):
    # Postgres keeps what pg_stat_activity showed for the rest of the transaction.
    cursor.execute("SELECT pg_stat_clear_snapshot()")
    cursor.execute(_OTHER_SESSIONS)
    others = [row[0] for row in cursor.fetchall()]
    if others:
        raise RuntimeError(
            f"Stop every process first (README, Troubleshooting): {', '.join(others)}"
            " connected to this database. A running process would go on using the"
            " old schema names."
        )


def schema_exists(cursor, name):
    cursor.execute("SELECT EXISTS (SELECT FROM pg_namespace WHERE nspname = %s)", [name])
    return cursor.fetchone()[0]


def rename(cursor, slug, old, new):
    if not schema_exists(cursor, old):
        raise RuntimeError(f"{slug}: no schema {old} to rename to {new}")
    if schema_exists(cursor, new):
        raise RuntimeError(f"{slug}: cannot rename {old} to {new}, {new} exists")
    # \m and \M are Postgres's word boundaries: org_acme is not found in org_acme_eu.
    # Any case: an unquoted ORG_ACME in a function body is org_acme to Postgres.
    cursor.execute(_NAMED_IN_TEXT, {"word": rf"\m{old}\M"})
    named = [row[0] for row in cursor.fetchall()]
    if named:
        raise RuntimeError(
            f"{slug}: {', '.join(named)} names the schema {old} in text, which a "
            f"rename to {new} would not change. Change it first."
        )
    cursor.execute(
        sql.SQL("ALTER SCHEMA {} RENAME TO {}")
        .format(sql.Identifier(old), sql.Identifier(new))
        .as_string()
    )


def rename_all(apps, schema_editor, new_name):
    Organization = apps.get_model("orgs", "Organization")
    organizations = Organization.objects.exclude(schema_name=PUBLIC).order_by("pk")
    with schema_editor.connection.cursor() as cursor:
        refuse_other_sessions(cursor)
        for org in organizations:
            new = new_name(org)
            if org.schema_name == new:
                continue
            rename(cursor, org.slug, org.schema_name, new)
            Organization.objects.filter(pk=org.pk).update(schema_name=new)


def to_ids(apps, schema_editor):
    rename_all(apps, schema_editor, lambda org: by_id(org.pk))


def to_slugs(apps, schema_editor):
    rename_all(apps, schema_editor, lambda org: by_slug(org.slug))


class Migration(migrations.Migration):
    dependencies = [
        ("orgs", "0005_public_id_unique"),
    ]

    operations = [
        migrations.RunPython(to_ids, to_slugs),
        migrations.AddConstraint(
            model_name="organization",
            constraint=models.CheckConstraint(
                condition=models.Q(schema_name="public")
                | models.Q(
                    schema_name=Concat(
                        models.Value("org_"), Cast("id", models.TextField())
                    )
                ),
                name="ck_organization_schema_name_is_id",
            ),
        ),
    ]
