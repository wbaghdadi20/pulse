"""check-migrations.py's rule that a new migration keeps the previous release working
(docs/adr/0041)."""

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = (
    Path(__file__).resolve().parent.parent
    / ".claude/skills/pulse-data/scripts/check-migrations.py"
)


def load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("check_migrations", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check_migrations = load()


def migration(*operations: str) -> str:
    body = "".join(f"        {operation},\n" for operation in operations)
    return (
        "from django.db import migrations, models\n\n\n"
        "class Migration(migrations.Migration):\n"
        "    operations = [\n"
        f"{body}"
        "    ]\n"
    )


def problems(tmp_path: Path, source: str) -> list[str]:
    path = tmp_path / "0099_new.py"
    path.write_text(source)
    found, _ = check_migrations.check(path, set(), contract=True)
    return [text for _, text in found]


def breaks(operation: str) -> str:
    return (
        f"{operation} breaks the previous release: two releases (ADR 0041), "
        'or mark it "# contract: <why it is safe>"'
    )


@pytest.mark.parametrize(
    "operation",
    [
        'migrations.RemoveField(model_name="monitor", name="url")',
        'migrations.DeleteModel(name="Monitor")',
        'migrations.RenameField(model_name="monitor", old_name="name", new_name="title")',
        'migrations.RenameModel(old_name="Monitor", new_name="Probe")',
        'migrations.AlterModelTable(name="monitor", table="probes")',
        'migrations.RemoveConstraint(model_name="monitor", name="uq_monitor_name")',
        'migrations.AddField(model_name="monitor", name="x", field=models.IntegerField())',
        'migrations.AddField(model_name="monitor", name="x", '
        "field=models.IntegerField(default=0))",
    ],
)
def test_an_unmarked_contracting_operation_is_a_problem(tmp_path, operation):
    name = operation.removeprefix("migrations.").split("(")[0]

    assert problems(tmp_path, migration(operation)) == [breaks(name)]


def test_a_marker_on_the_line_or_the_line_above_is_enough(tmp_path):
    source = migration(
        "migrations.RemoveField(  # contract: unread since 0.3\n"
        '            model_name="monitor", name="a")',
        '# contract: unread since 0.3\n        migrations.RemoveField(model_name="monitor", name="b")',
    )

    assert problems(tmp_path, source) == []


def test_a_marker_two_lines_above_is_not(tmp_path):
    source = migration(
        "# contract: too far\n\n"
        '        migrations.RemoveField(model_name="monitor", name="a")'
    )

    assert problems(tmp_path, source) == [breaks("RemoveField")]


@pytest.mark.parametrize(
    "operation",
    [
        'migrations.AddField(model_name="monitor", name="x", '
        "field=models.IntegerField(null=True))",
        'migrations.AddField(model_name="monitor", name="x", '
        "field=models.IntegerField(db_default=0))",
        'migrations.AddField(model_name="monitor", name="x", '
        'field=models.ManyToManyField(to="teams.team"))',
        'migrations.RemoveConstraint(model_name="monitor", name="ck_monitor_x")',
        'migrations.AddIndex(model_name="monitor", index=models.Index(fields=["name"], name="ix"))',
    ],
)
def test_operations_the_previous_release_survives_pass(tmp_path, operation):
    assert problems(tmp_path, migration(operation)) == []


def test_a_field_added_to_a_model_the_migration_creates_passes(tmp_path):
    source = migration(
        'migrations.CreateModel(name="Probe", fields=[("id", models.BigAutoField(primary_key=True))])',
        'migrations.AddField(model_name="probe", name="x", field=models.IntegerField())',
    )

    assert problems(tmp_path, source) == []


def test_state_operations_are_skipped_and_database_operations_are_not(tmp_path):
    state_only = migration(
        "migrations.SeparateDatabaseAndState(state_operations=["
        'migrations.RemoveField(model_name="monitor", name="url")])'
    )
    on_the_database = migration(
        "migrations.SeparateDatabaseAndState(database_operations=["
        'migrations.RemoveField(model_name="monitor", name="url")])'
    )

    assert problems(tmp_path, state_only) == []
    assert problems(tmp_path, on_the_database) == [breaks("RemoveField")]


def test_operations_the_previous_release_may_not_survive_get_a_reminder(tmp_path):
    path = tmp_path / "0099_new.py"
    path.write_text(
        migration(
            'migrations.AlterField(model_name="monitor", name="x", field=models.IntegerField())'
        )
    )

    _, reminders = check_migrations.check(path, set(), contract=True)

    assert any(
        "AlterField: does the previous release still work? (ADR 0041)" in r
        for r in reminders
    )


def test_all_leaves_the_rule_out(tmp_path):
    path = tmp_path / "0099_new.py"
    path.write_text(
        migration('migrations.RemoveField(model_name="monitor", name="url")')
    )

    assert check_migrations.check(path, set()) == ([], [])


# --- a constraint dropped and added again, atomic = False --------------------------


FOREIGN_KEY = (
    'field=models.ForeignKey("monitors.monitor", models.CASCADE, db_index=False)'
)
SWAPPED = "ALTER TABLE checks DROP CONSTRAINT ck_x, ADD CONSTRAINT ck_x CHECK (a > 0)"


def not_atomic(source: str) -> str:
    return source.replace(
        "    operations = [", "    atomic = False\n    operations = ["
    )


def stoppable(tmp_path: Path, source: str) -> list[str]:
    """What --all finds, so without the rule on the previous release."""
    path = tmp_path / "0099_new.py"
    path.write_text(source)
    found, _ = check_migrations.check(path, set())
    return [text for _, text in found]


@pytest.mark.parametrize(
    "operation",
    [
        f'migrations.AlterField("incident", "monitor", {FOREIGN_KEY})',
        'migrations.RenameField("incident", "monitor", "probe")',
        'migrations.RenameModel("Monitor", "Probe")',
        "migrations.SeparateDatabaseAndState(database_operations=["
        f'migrations.AlterField("incident", "monitor", {FOREIGN_KEY})])',
    ],
)
def test_an_operation_that_makes_a_key_again_needs_a_transaction(tmp_path, operation):
    (problem,) = stoppable(tmp_path, not_atomic(migration(operation)))

    assert "drops foreign keys and adds them again, each its own commit" in problem
    assert stoppable(tmp_path, migration(operation)) == []


ALTERED = f'migrations.AlterField("incident", "monitor", {FOREIGN_KEY})'


@pytest.mark.parametrize(
    "source",
    [
        migration(ALTERED).replace(
            "    operations = [", "    atomic: bool = False\n    operations = ["
        ),
        "Change = migrations.AlterField\n"
        + not_atomic(migration(ALTERED.replace("migrations.AlterField", "Change"))),
        "from django.db.migrations import AlterField as Change\n"
        + not_atomic(migration(ALTERED.replace("migrations.AlterField", "Change"))),
        "def forward(apps, schema_editor):\n"
        "    schema_editor.alter_field(model, old, new)\n"
        + not_atomic(migration("migrations.RunPython(forward, forward)")),
    ],
    ids=["atomic annotated", "another name", "imported as", "by the schema editor"],
)
def test_the_same_written_another_way_is_found(tmp_path, source):
    (problem,) = stoppable(tmp_path, source)

    assert "each its own commit" in problem


def test_the_words_in_a_comment_do_not_make_a_migration_non_atomic(tmp_path):
    assert stoppable(tmp_path, "# not atomic = False\n" + migration(ALTERED)) == []


@pytest.mark.parametrize(
    "operations",
    [
        (
            'migrations.RemoveConstraint(model_name="check", name="ck_x")',
            'migrations.AddConstraint(model_name="check", constraint='
            'models.CheckConstraint(condition=models.Q(a=1), name="ck_x"))',
        ),
        (
            'migrations.RemoveConstraint("check", "ck_x")',
            'migrations.AddConstraint("check", '
            'models.CheckConstraint(condition=models.Q(a=1), name="ck_x"))',
        ),
        (
            'migrations.RunSQL("ALTER TABLE checks DROP CONSTRAINT IF EXISTS ck_x", "")',
            'migrations.RunSQL("ALTER TABLE checks ADD CONSTRAINT ck_x CHECK (a > 0)", "")',
        ),
        (
            'migrations.RunSQL("ALTER TABLE checks DROP CONSTRAINT ck_x; '
            'ALTER TABLE checks ADD CONSTRAINT ck_x CHECK (a > 0)", "")',
        ),
    ],
    ids=["operations", "positional", "two RunSQL", "one RunSQL, two statements"],
)
def test_a_constraint_dropped_and_added_in_two_commits_is_a_problem(
    tmp_path, operations
):
    source = migration(*operations)

    assert stoppable(tmp_path, not_atomic(source)) == [
        "ck_x is dropped and added again in separate commits (atomic = False): "
        "do both in one ALTER TABLE statement"
    ]
    assert stoppable(tmp_path, source) == []


@pytest.mark.parametrize(
    "operation",
    [
        f'migrations.RunSQL("{SWAPPED}", "")',
        "migrations.SeparateDatabaseAndState(state_operations=["
        f'migrations.AlterField("incident", "monitor", {FOREIGN_KEY})])',
        f'RemoveForeignKeyIndexConcurrently("incident", "monitor", {FOREIGN_KEY})',
    ],
    ids=["one statement", "state only", "the index alone"],
)
def test_what_no_stop_can_leave_half_done_passes(tmp_path, operation):
    assert stoppable(tmp_path, not_atomic(migration(operation))) == []


def test_a_swap_whose_text_is_a_name_of_the_module_is_read(tmp_path):
    source = "DROP = 'ALTER TABLE checks DROP CONSTRAINT ck_x'\n" + not_atomic(
        migration(
            'migrations.RunSQL(DROP, "")',
            'migrations.RunSQL("ALTER TABLE checks ADD CONSTRAINT ck_x CHECK (a > 0)", "")',
        )
    )

    assert len(stoppable(tmp_path, source)) == 1


# --- --since <tag> ----------------------------------------------------------------


def git(repository: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.name=ci", "-c", "user.email=ci@example.com", *args],
        cwd=repository,
        check=True,
        capture_output=True,
    )


@pytest.fixture
def released(tmp_path: Path, monkeypatch) -> Path:
    """A repository whose tag v0.2.0 has monitors' 0001; 0002 is new since."""
    (tmp_path / "config").mkdir()
    (tmp_path / "config/settings.py").write_text('TENANT_APPS = ["monitors"]\n')
    (tmp_path / "monitors/migrations").mkdir(parents=True)
    (tmp_path / "monitors/migrations/0001_initial.py").write_text(
        migration('migrations.RemoveField(model_name="monitor", name="old")')
    )
    git(tmp_path, "init", "--quiet")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "--quiet", "-m", "first")
    git(tmp_path, "tag", "-a", "v0.2.0", "-m", "v0.2.0")
    (tmp_path / "monitors/migrations/0002_new.py").write_text(
        migration('migrations.RemoveField(model_name="monitor", name="url")')
    )
    monkeypatch.chdir(tmp_path)
    return tmp_path


def run(monkeypatch, *arguments: str) -> int:
    monkeypatch.setattr(sys, "argv", ["check-migrations.py", *arguments])
    return int(check_migrations.main())


def test_since_checks_only_the_migrations_the_tag_lacks(released, monkeypatch, capsys):
    assert run(monkeypatch, "--since", "v0.2.0") == 1

    out = capsys.readouterr().out
    assert "monitors/migrations/0002_new.py" in out
    assert "0001_initial" not in out
    assert breaks("RemoveField") in out


def test_since_with_nothing_new_passes(released, monkeypatch, capsys):
    (released / "monitors/migrations/0002_new.py").unlink()

    assert run(monkeypatch, "--since", "v0.2.0") == 0
    assert capsys.readouterr().out == "no migration since v0.2.0\n"


def test_since_an_unknown_tag_exits_2(released, monkeypatch, capsys):
    assert run(monkeypatch, "--since", "v9.9.9") == 2
    assert capsys.readouterr().err == "no tag v9.9.9\n"
