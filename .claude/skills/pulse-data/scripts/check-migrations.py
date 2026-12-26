#!/usr/bin/env python3
"""List what review must check in Pulse migrations. Read-only; run from the repo root.

    check-migrations.py              the migrations added or changed against
                                     origin/main, committed or not
    check-migrations.py <file>...    the migration files given
    check-migrations.py --since <tag>
                                     the migrations the release <tag> does not
                                     have; what CI's compat job runs
    check-migrations.py --all        every migration of the root apps, one line
                                     per problem; what CI's ci job runs

Except with --all, a new migration must also keep the previous release working
(docs/adr/0041): an operation that drops, renames, removes a uq_ constraint or
adds a NOT NULL column without a database default is a problem unless
"# contract: <why it is safe>" is on its line or the line above.

Exit status 1 when a problem is listed; reminders alone leave it 0, and --all does
not print them. A problem in RELEASED_BEFORE_THE_RULE prints as known and never
fails: those migrations were released before their rule existed and are never
edited. In a migration with atomic = False each statement commits by itself, so one
that drops a constraint and adds it again in another is a problem. Not seen: SQL that
a RunPython runs or a file puts together, and code a migration imports. Exit status 2 outside the repository root, when --all finds nothing, or
when --since names no tag.
"""

import ast
import re
import subprocess
import sys
from pathlib import Path

LARGE_MODELS = {"check", "checkhour"}
SHARED_TARGETS = ("orgs.", "accounts.")
RELEASED_BEFORE_THE_RULE: frozenset[tuple[str, str]] = frozenset(
    {
        (
            "monitors/migrations/0002_index_checks_monitor_checked_at.py",
            "plain AddIndex on a large table: build it concurrently",
        ),
        (
            "monitors/migrations/0011_checks_covering_index.py",
            "use core.migration_operations, not django.contrib.postgres",
        ),
    }
)

Problem = tuple[int, str]

# Operations the previous release's code cannot run against (docs/adr/0041).
CONTRACTING = {
    "RemoveField",
    "DeleteModel",
    "RenameField",
    "RenameModel",
    "AlterModelTable",
}
# Pulse names its unique constraints uq_*: the previous release maps their
# violations to errors, so it relies on them.
UNIQUE_PREFIX = "uq_"
# Around these Django drops a column's foreign keys and adds them again.
REMAKES_CONSTRAINTS = {"AlterField", "RenameField", "RenameModel", "alter_field"}
DROPPED = re.compile(r"\bDROP\s+CONSTRAINT\s+(?:IF\s+EXISTS\s+)?\"?(\w+)", re.I)
ADDED = re.compile(r"\bADD\s+CONSTRAINT\s+\"?(\w+)", re.I)
ASK_PREVIOUS_RELEASE = ("AlterField", "AddConstraint", "RunSQL", "RunPython")
MARKER = "# contract:"


def changed_migrations() -> list[Path]:
    def git(*args: str) -> list[str]:
        out = subprocess.run(["git", *args], capture_output=True, text=True, check=True)
        return out.stdout.split()

    names = git("diff", "--name-only", "--diff-filter=AM", "origin/main")
    names += git("ls-files", "--others", "--exclude-standard")
    return sorted(
        {Path(n) for n in names if "/migrations/0" in n and n.endswith(".py")}
    )


def tenant_apps() -> set[str]:
    for node in ast.parse(Path("config/settings.py").read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "TENANT_APPS" for t in node.targets
        ):
            return set(ast.literal_eval(node.value))
    return set()


def name_of(call: ast.Call) -> str:
    return getattr(call.func, "attr", getattr(call.func, "id", ""))


def kwarg(call: ast.Call, key: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == key), None)


def check(
    path: Path, tenant: set[str], *, contract: bool = False
) -> tuple[list[Problem], list[str]]:
    source = path.read_text()
    tree = ast.parse(source)
    app = path.parts[0]
    problems: list[Problem] = []
    reminders: list[str] = []
    if contract:
        problems, reminders = contract_problems(tree, source)
    atomic_false = commits_each_statement(tree)
    if atomic_false:
        problems += stoppable_problems(tree)
    contrib_ops = any(
        isinstance(n, ast.ImportFrom)
        and (n.module or "").startswith("django.contrib.postgres")
        for n in ast.walk(tree)
    )
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").endswith(".models"):
            if (node.module or "").split(".")[0] not in ("django",):
                problems.append(
                    (
                        node.lineno,
                        f"imports {node.module}: use apps.get_model (historical models)",
                    )
                )
        if not isinstance(node, ast.Call):
            continue
        name, line = name_of(node), node.lineno
        if name in ("RunPython", "RunSQL"):
            reverse = kwarg(node, "reverse_code") or kwarg(node, "reverse_sql")
            if len(node.args) < 2 and reverse is None:
                problems.append(
                    (line, f"{name} without a reverse (real code or .noop)")
                )
        if name.endswith("Concurrently"):
            if not atomic_false:
                problems.append((line, f"{name} needs atomic = False on the migration"))
            if contrib_ops:
                problems.append(
                    (line, "use core.migration_operations, not django.contrib.postgres")
                )
        if name in ("AddIndex", "RemoveIndex"):
            model = kwarg(node, "model_name")
            if isinstance(model, ast.Constant) and model.value in LARGE_MODELS:
                problems.append(
                    (line, f"plain {name} on a large table: build it concurrently")
                )
        if name in ("AddConstraint", "AlterField") and app in tenant:
            reminders.append(
                f"line {line}: {name}: do stored rows break it? fix them first under LOCK TABLE; "
                "with customer data, two releases (NOT VALID, then VALIDATE)"
            )
        if name in ("ForeignKey", "OneToOneField") and app in tenant and node.args:
            target = node.args[0]
            to_shared = isinstance(target, ast.Constant) and str(
                target.value
            ).startswith(SHARED_TARGETS)
            constraint = kwarg(node, "db_constraint")
            no_constraint = (
                isinstance(constraint, ast.Constant) and constraint.value is False
            )
            if to_shared and not no_constraint:
                problems.append(
                    (line, "foreign key across schemas: db_constraint=False")
                )
        if isinstance(node.func, ast.Name) and node.func.id == "RuntimeError":
            reminders.append(
                f"line {line}: a refusal: add its preflight Check to PREFLIGHT_CHECKS"
            )
    if app in tenant:
        reminders.append(
            "tenant app: runs in the template and every organization; test both ways"
        )
    return problems, reminders


def commits_each_statement(tree: ast.Module) -> bool:
    """Whether the migration's class says atomic = False, annotated or not."""
    return any(
        isinstance(target, ast.Name)
        and target.id == "atomic"
        and isinstance(line.value, ast.Constant)
        and line.value.value is False
        for node in tree.body
        if isinstance(node, ast.ClassDef)
        for line in node.body
        if isinstance(line, ast.Assign | ast.AnnAssign)
        for target in (line.targets if isinstance(line, ast.Assign) else [line.target])
    )


def named(node: ast.AST) -> str:
    """The name a node mentions; an import's only where it gives it another."""
    if isinstance(node, ast.alias):
        return node.name if node.asname else ""
    return getattr(node, "attr", getattr(node, "id", ""))


def in_state_operations(tree: ast.AST) -> set[int]:
    """The nodes that never reach the database, by id()."""
    return {
        id(inner)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and name_of(node) == "SeparateDatabaseAndState"
        for value in [kwarg(node, "state_operations")]
        if value is not None
        for inner in ast.walk(value)
    }


def stoppable_problems(tree: ast.Module) -> list[Problem]:
    """Where a run stopped between two commits leaves a constraint out: Django adds
    back only what it dropped in the same run, so running it again never does."""
    state_only = in_state_operations(tree)
    texts = {
        target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    problems: list[Problem] = []
    dropped: list[tuple[int, str]] = []
    added: set[str] = set()
    for node in ast.walk(tree):
        if id(node) in state_only:
            continue
        # Any mention, not only a call: a second name for one is found where it is given.
        if (mention := named(node)) in REMAKES_CONSTRAINTS:
            problems.append(
                (
                    node.lineno,
                    f"{mention} in a migration with atomic = False: Django drops "
                    "foreign keys and adds them again, each its own commit. Put it in "
                    "an atomic migration (only db_index=False on a foreign key: "
                    "RemoveForeignKeyIndexConcurrently)",
                )
            )
        if not isinstance(node, ast.Call):
            continue
        name, line = name_of(node), node.lineno
        if name == "RemoveConstraint":
            dropped += [(line, constraint) for constraint in strings(node, "name", 1)]
        elif name == "AddConstraint":
            for constraint in ast.walk(node):
                if isinstance(constraint, ast.Call):
                    added.update(strings(constraint, "name"))
        elif name == "RunSQL":
            forward = kwarg(node, "sql") or (node.args[0] if node.args else None)
            for statement in statements(forward, texts):
                adds = set(ADDED.findall(statement))
                drops = set(DROPPED.findall(statement))
                added |= adds - drops
                dropped += [(line, constraint) for constraint in sorted(drops - adds)]
    problems += [
        (
            line,
            f"{constraint} is dropped and added again in separate commits (atomic = "
            "False): do both in one ALTER TABLE statement",
        )
        for line, constraint in dropped
        if constraint in added
    ]
    return problems


def strings(call: ast.Call, key: str, position: int | None = None) -> list[str]:
    value = kwarg(call, key)
    if value is None and position is not None and len(call.args) > position:
        value = call.args[position]
    return [str(value.value)] if isinstance(value, ast.Constant) else []


def statements(sql: ast.expr | None, texts: dict[str, object]) -> list[str]:
    """The statements of a RunSQL's argument: a text, a list of them, or the name of
    a text of the module."""
    if sql is None:
        return []
    parts = [
        str(node.value) if isinstance(node, ast.Constant) else str(texts[node.id])
        for node in ast.walk(sql)
        if isinstance(node, ast.Constant)
        or (isinstance(node, ast.Name) and node.id in texts)
    ]
    return [statement for part in parts for statement in part.split(";")]


def contract_problems(tree: ast.AST, source: str) -> tuple[list[Problem], list[str]]:
    """Operations of a new migration that break the previous release, unmarked."""
    lines = source.splitlines()
    state_only = in_state_operations(tree)
    created = {
        str(model.value).lower()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and name_of(node) == "CreateModel"
        for model in [kwarg(node, "name") or (node.args[0] if node.args else None)]
        if isinstance(model, ast.Constant)
    }
    problems: list[Problem] = []
    reminders: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or id(node) in state_only:
            continue
        name, line = name_of(node), node.lineno
        if breaks_previous_release(node, name, created) and not marked(lines, line):
            problems.append(
                (
                    line,
                    f"{name} breaks the previous release: two releases (ADR 0041), "
                    'or mark it "# contract: <why it is safe>"',
                )
            )
        if name in ASK_PREVIOUS_RELEASE:
            reminders.append(
                f"line {line}: {name}: does the previous release still work? (ADR 0041)"
            )
    return problems, reminders


def breaks_previous_release(call: ast.Call, name: str, created: set[str]) -> bool:
    if name in CONTRACTING:
        return True
    if name == "RemoveConstraint":
        removed = kwarg(call, "name")
        return isinstance(removed, ast.Constant) and str(removed.value).startswith(
            UNIQUE_PREFIX
        )
    if name != "AddField":
        return False
    model = kwarg(call, "model_name") or (call.args[0] if call.args else None)
    if isinstance(model, ast.Constant) and str(model.value).lower() in created:
        return False
    field = kwarg(call, "field") or (call.args[2] if len(call.args) > 2 else None)
    if not isinstance(field, ast.Call) or name_of(field) == "ManyToManyField":
        return False
    null = kwarg(field, "null")
    nullable = isinstance(null, ast.Constant) and null.value is True
    return not nullable and kwarg(field, "db_default") is None


def marked(lines: list[str], line: int) -> bool:
    return any(MARKER in lines[n - 1] for n in (line, line - 1) if 0 < n <= len(lines))


def since(tag: str) -> list[Path] | None:
    """The migration files the tag does not have; None if there is no such tag."""
    listed = subprocess.run(
        ["git", "ls-tree", "-r", "--name-only", f"{tag}^{{commit}}"],
        capture_output=True,
        text=True,
    )
    if listed.returncode != 0:
        return None
    released = set(listed.stdout.split())
    return [
        path
        for path in sorted(Path().glob("*/migrations/[0-9]*.py"))
        if path.as_posix() not in released
    ]


def known(path: Path, text: str) -> bool:
    return (path.as_posix(), text) in RELEASED_BEFORE_THE_RULE


def check_all(tenant: set[str]) -> int:
    paths = sorted(Path().glob("*/migrations/[0-9]*.py"))
    if not paths:
        print("no migration found: run from the Pulse repository root", file=sys.stderr)
        return 2
    failing = 0
    for path in paths:
        problems, _ = check(path, tenant)
        for line, text in problems:
            where = f"{path.as_posix()}:{line}"
            if known(path, text):
                print(f"{where}: known (released before the rule): {text}")
            else:
                failing += 1
                print(f"{where}: problem: {text}")
    print(f"{len(paths)} migrations checked, {failing} problems")
    return 1 if failing else 0


def main() -> int:
    arguments = sys.argv[1:]
    if {"-h", "--help"} & set(arguments):
        print((__doc__ or "").strip())
        return 0
    if not Path("config/settings.py").exists():
        print("run from the Pulse repository root", file=sys.stderr)
        return 2
    tenant = tenant_apps()
    if "--all" in arguments:
        if len(arguments) > 1:
            print("--all takes no files", file=sys.stderr)
            return 2
        return check_all(tenant)
    if arguments[:1] == ["--since"]:
        if len(arguments) != 2:
            print("--since takes one tag", file=sys.stderr)
            return 2
        new = since(arguments[1])
        if new is None:
            print(f"no tag {arguments[1]}", file=sys.stderr)
            return 2
        if not new:
            print(f"no migration since {arguments[1]}")
            return 0
        paths = new
    else:
        paths = [Path(a) for a in arguments] or changed_migrations()
    if not paths:
        print("no migration added or changed against origin/main")
        return 0
    failed = False
    for path in paths:
        problems, reminders = check(path, tenant, contract=True)
        print(path)
        for line, text in problems:
            if known(path, text):
                print(f"  known (released before the rule): line {line}: {text}")
            else:
                failed = True
                print(f"  problem: line {line}: {text}")
        for reminder in reminders:
            print(f"  check: {reminder}")
    print(
        "then: migrate with migrate_all, never plain migrate (make migrate only where "
        "the dev stack runs from this checkout); run the tests once with --create-db; "
        "add the way back to README Releases if unapplying is not enough"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
