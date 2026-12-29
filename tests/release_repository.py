"""A small repository with the release's own files and scripts, its origin, and a `gh` that
answers from a file, for running the release workflows' steps as they are written."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
COPIED = (
    ".github/compat_baseline.py",
    ".github/release-please-manifest.json",
    ".github/release_due.py",
    ".github/release_files.py",
    ".github/release_pull_request.py",
    "config/settings.py",
    "docs/openapi.yaml",
    "orgs/releases.py",
)
GH = """#!{python}
import json, pathlib, sys
here = pathlib.Path(__file__).parent
with open(here / "asked", "a") as asked:
    asked.write(json.dumps(" ".join(sys.argv[1:])) + "\\n")
if "-X" in sys.argv:
    sys.exit(0)
answers = json.loads((here / "answers").read_text())
call = " ".join(sys.argv[1:])
if call not in answers:
    sys.exit("gh: Not Found (HTTP 404)")
if isinstance(answers[call], str):
    sys.exit(answers[call])
print(json.dumps(answers[call]))
"""


def git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=path, capture_output=True, text=True, check=True
    ).stdout.strip()


class Repository:
    def __init__(self, folder: Path, *, released: str) -> None:
        self.path = folder / "checkout"
        self.bin = folder / "bin"
        self.bin.mkdir()
        gh = self.bin / "gh"
        gh.write_text(GH.format(python=sys.executable))
        gh.chmod(0o755)
        (self.bin / "python").symlink_to(sys.executable)
        self.github_answers({})
        git(folder, "init", "--quiet", "--bare", "--initial-branch=main", "origin")
        git(folder, "clone", "--quiet", str(folder / "origin"), "checkout")
        git(self.path, "switch", "--quiet", "--orphan", "main")
        git(self.path, "config", "user.name", "carol")
        git(self.path, "config", "user.email", "carol@example.com")
        for name in COPIED:
            (self.path / name).parent.mkdir(exist_ok=True)
            shutil.copy(ROOT / name, self.path / name)
        (self.path / ".github" / "withdrawn_releases.txt").write_text("# none\n")
        self.commit("first")
        git(self.path, "tag", "v96.0.0")
        self.release_commit(released)
        self.tag(released)

    def run(self, *command: str, **env: str) -> subprocess.CompletedProcess[str]:
        kept = {k: v for k, v in os.environ.items() if not k.startswith("GITHUB_")}
        path = f"{self.bin}:{os.environ['PATH']}"
        return subprocess.run(
            command,
            cwd=self.path,
            env={**kept, "PATH": path, "PYTHONDONTWRITEBYTECODE": "1", **env},
            capture_output=True,
            text=True,
            check=False,
        )

    def head(self) -> str:
        return git(self.path, "rev-parse", "HEAD")

    def on_origin(self, ref: str) -> str:
        return git(self.path.parent / "origin", "rev-parse", ref)

    def commit(self, message: str, files: dict[str, str] | None = None) -> str:
        """Commits on main and pushes."""
        for name, text in (files or {}).items():
            (self.path / name).write_text(text)
        git(self.path, "add", "--all")
        git(self.path, "commit", "--quiet", "--allow-empty", "--message", message)
        git(self.path, "push", "--quiet", "origin", "HEAD")
        return self.head()

    def release_commit(self, version: str, message: str = "") -> str:
        written = self.run("python", ".github/release_files.py", version)
        assert written.returncode == 0, written.stderr
        return self.commit(message or f"chore(main): release {version}")

    def tag(self, version: str) -> None:
        git(self.path, "tag", "--annotate", f"v{version}", "--message", f"v{version}")
        git(self.path, "push", "--quiet", "origin", f"v{version}")

    def push_branch(self, branch: str, files: dict[str, str]) -> None:
        """As release-please does through the API: a commit on main, not checked out."""
        main = self.head()
        git(self.path, "switch", "--quiet", "--create", branch)
        self.commit("someone's words", files)
        git(self.path, "switch", "--quiet", "main")
        git(self.path, "branch", "--quiet", "--delete", "--force", branch)
        assert self.head() == main

    def github_answers(self, answers: dict[str, Any]) -> None:
        """By the call's arguments; a string is an error, no answer a 404."""
        (self.bin / "answers").write_text(json.dumps(answers))

    def github_was_asked(self) -> list[str]:
        asked = self.bin / "asked"
        if not asked.exists():
            return []
        return [json.loads(line) for line in asked.read_text().splitlines()]
