#!/usr/bin/env python3
"""List what review must check in Pulse migrations. Read-only; run from the repo root.

    check-migrations.py              the migrations added or changed against
                                     origin/main, committed or not
    check-migrations.py <file>...    the migration files given
    check-migrations.py --all        every migration of the root apps, one line
                                     per problem; what CI runs

Exit status 1 when a problem is listed; reminders alone leave it 0, and --all does
not print them. A problem in RELEASED_BEFORE_THE_RULE prints as known and never
fails: those migrations were released before their rule existed and are never
edited. Exit status 2 outside the repository root, or when --all finds nothing.
"""

import ast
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


def check(path: Path, tenant: set[str]) -> tuple[list[Problem], list[str]]:
    source = path.read_text()
    tree = ast.parse(source)
    app = path.parts[0]
    problems: list[Problem] = []
    reminders: list[str] = []
    atomic_false = "atomic = False" in source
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
    paths = [Path(a) for a in arguments] or changed_migrations()
    if not paths:
        print("no migration added or changed against origin/main")
        return 0
    failed = False
    for path in paths:
        problems, reminders = check(path, tenant)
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
