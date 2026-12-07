#!/usr/bin/env python3
"""List tenant-boundary problems in Pulse's code. Read-only; run from the repo root.

    check-tenant-boundaries.py
    check-tenant-boundaries.py --changed <base> <sha>

- a relation between a tenant app and a shared app that is a real foreign key
  (needs db_constraint=False and on_delete=DO_NOTHING; shared -> tenant never)
- a schema switch outside orgs/tenancy.py and orgs/middleware.py, tests and
  migrations included, unless "# noqa: TID251" is on one of the call's lines
  (the marker ruff's banned-api check also honours). A switch is a call named
  schema_context, tenant_context, set_schema, set_schema_to_public or
  set_tenant, or x.activate() / x.deactivate() with no arguments (an
  organization's TenantMixin methods) on any x not imported from django.utils.
  Not seen: a switch reached through getattr() or a method kept in a variable
- to review: SQL passed to execute() as an f-string, a % format or .format()
  outside tests/ and migrations (fine when it inlines an ORM query from sql_with_params() and
  passes its params, as monitors/uptime.py does; never with input or a schema)

Exit status 1 when a problem is listed; review items alone leave it 0.

With --changed, it lists instead every raw-SQL call site (execute, executemany,
.raw, RawSQL, .extra) in the Python files changed between the fork point of
<base> and <sha>, changed lines or not, as each file is at <sha>:
path:line: text. Exit status 0, or 2 when git cannot answer.
"""

import argparse
import ast
import os
import re
import subprocess
import sys
from pathlib import Path

RELATIONS = {"ForeignKey", "OneToOneField", "ManyToManyField"}
SWITCHES = {
    "schema_context",
    "tenant_context",
    "set_schema",
    "set_schema_to_public",
    "set_tenant",
}
INSTANCE_SWITCHES = {"activate", "deactivate"}
SWITCH_ALLOWED = ("orgs/tenancy.py", "orgs/middleware.py")
EXEMPT = "# noqa: TID251"
SKIP_DIRS = {".venv", ".worktrees", "mutants", "node_modules", "__pycache__", ".git"}
RAW_SQL = re.compile(r"\bexecute(?:many)?\s*\(|\.raw\s*\(|\bRawSQL\b|\.extra\s*\(")


def app_lists(root: Path) -> tuple[set[str], set[str]]:
    tree = ast.parse((root / "config/settings.py").read_text())
    found: dict[str, set[str]] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.List):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id in (
                    "SHARED_APPS",
                    "TENANT_APPS",
                ):
                    found[target.id] = {
                        e.value.split(".")[-1]
                        for e in node.value.elts
                        if isinstance(e, ast.Constant) and isinstance(e.value, str)
                    }
    return found.get("SHARED_APPS", set()), found.get("TENANT_APPS", set())


def target_app(arg: ast.expr, imports: dict[str, str], own: str) -> str | None:
    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        return arg.value.split(".")[0] if "." in arg.value else own
    if isinstance(arg, ast.Attribute) and arg.attr == "AUTH_USER_MODEL":
        return "accounts"
    if isinstance(arg, ast.Name):
        return imports.get(arg.id, own)
    return None


def relations(path: Path, app: str, shared: set[str], tenant: set[str]) -> list[str]:
    tree = ast.parse(path.read_text())
    imports = {
        alias.asname or alias.name: (node.module or "").lstrip(".").split(".")[0] or app
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
    }
    problems = []
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args):
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        if name not in RELATIONS:
            continue
        other = target_app(node.args[0], imports, app)
        where = f"{path}:{node.lineno}"
        if app in shared and other in tenant:
            problems.append(f"{where}: shared app {app} points at tenant app {other}")
        if app in tenant and other in shared:
            kwargs = {k.arg: ast.unparse(k.value) for k in node.keywords}
            on_delete = kwargs.get(
                "on_delete", ast.unparse(node.args[1]) if len(node.args) > 1 else ""
            )
            if kwargs.get("db_constraint") != "False" or not on_delete.endswith(
                "DO_NOTHING"
            ):
                problems.append(
                    f"{where}: {app} -> {other} crosses schemas: needs db_constraint=False, "
                    "on_delete=DO_NOTHING, and a require_active_member-style check on write"
                )
    return problems


def django_utils_names(tree: ast.AST) -> set[str]:
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith(
            "django.utils"
        ):
            names |= {alias.asname or alias.name for alias in node.names}
        if isinstance(node, ast.Import):
            names |= {
                alias.asname
                for alias in node.names
                if alias.asname and alias.name.startswith("django.utils")
            }
    return names


def is_switch(node: ast.Call, name: str, django_utils: set[str]) -> bool:
    if name in SWITCHES:
        return True
    if name not in INSTANCE_SWITCHES or node.args or node.keywords:
        return False
    if not isinstance(node.func, ast.Attribute):
        return False
    receiver = ast.unparse(node.func.value)
    return receiver not in django_utils and not receiver.startswith("django.utils.")


def code(path: Path, rel: str) -> tuple[list[str], list[str]]:
    problems, review = [], []
    source = path.read_text()
    # AST line numbers count "\n" only; splitlines() also splits on \f, U+2028 and others.
    lines = source.split("\n")
    tree = ast.parse(source)
    django_utils = django_utils_names(tree)
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        spanned = lines[node.lineno - 1 : node.end_lineno or node.lineno]
        if (
            is_switch(node, name, django_utils)
            and not rel.startswith(SWITCH_ALLOWED)
            and not any(EXEMPT in line for line in spanned)
        ):
            problems.append(
                f"{rel}:{node.lineno}: {name}() outside orgs.tenancy: use in_schema/in_public"
            )
        if (
            name in ("execute", "executemany")
            and node.args
            and not rel.startswith("tests/")
        ):
            sql = node.args[0]
            built = (
                isinstance(sql, ast.JoinedStr)
                or (isinstance(sql, ast.BinOp) and isinstance(sql.op, ast.Mod))
                or (
                    isinstance(sql, ast.Call)
                    and getattr(sql.func, "attr", "") == "format"
                )
            )
            if built:
                review.append(f"{rel}:{node.lineno}: review: SQL built in Python")
    return problems, review


def git(*args: str, cwd: Path | None = None) -> bytes:
    done = subprocess.run(
        ["git", *args],
        capture_output=True,
        cwd=cwd,
        env=dict(os.environ, GIT_OPTIONAL_LOCKS="0"),
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"git {args[0]}: {done.stderr.decode(errors='replace').strip()}"
        )
    return done.stdout


def raw_sql_sites(base: str, sha: str) -> list[str]:
    top = Path(git("rev-parse", "--show-toplevel").decode().strip())
    commits = []
    for ref in (base, sha):
        if ref.startswith("-"):
            raise RuntimeError(f"not a commit: {ref}")
        commits.append(
            git("rev-parse", "--verify", f"{ref}^{{commit}}", cwd=top).decode().strip()
        )
    base_sha, head_sha = commits
    names = (
        git(
            "diff",
            "-z",
            "--name-only",
            "--diff-filter=d",
            "--no-renames",
            f"{base_sha}...{head_sha}",
            "--",
            "*.py",
            cwd=top,
        )
        .decode()
        .split("\0")
    )
    sites = []
    for name in filter(None, names):
        text = git("cat-file", "blob", f"{head_sha}:{name}", cwd=top)
        shown = name if name.isprintable() else repr(name)
        for number, line in enumerate(text.decode(errors="replace").splitlines(), 1):
            if RAW_SQL.search(line):
                sites.append(f"{shown}:{number}: {line.strip()}")
    return sites


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--changed", nargs=2, metavar=("BASE", "SHA"))
    args = parser.parse_args()
    if args.changed:
        try:
            sites = raw_sql_sites(*args.changed)
        except RuntimeError as problem:
            print(f"check-tenant-boundaries: {problem}", file=sys.stderr)
            return 2
        print("\n".join(sites) or "no raw-SQL call site in the changed Python files")
        return 0
    root = Path.cwd()
    if not (root / "config/settings.py").exists():
        print("run from the Pulse repository root", file=sys.stderr)
        return 2
    shared, tenant = app_lists(root)
    problems, review = [], []
    for app in sorted(shared | tenant):
        models = root / app / "models.py"
        if models.exists():
            problems += relations(models.relative_to(root), app, shared, tenant)
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root)
        if SKIP_DIRS & set(rel.parts) or rel.parts[0] in ("shop", "flaky"):
            continue
        found, to_review = code(rel, rel.as_posix())
        problems += found
        if "migrations" not in rel.parts:
            review += to_review
    print("\n".join(problems + review) or "nothing found")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
