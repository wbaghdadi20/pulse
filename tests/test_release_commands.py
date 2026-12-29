"""The commands README gives whoever approves or makes a release (docs/adr/0075), run as
they are written in a repository where someone with write access did all they can to change
what the commands show. Each trick is also seen to work on a command without its guard."""

import re
import textwrap
from pathlib import Path

import pytest

from tests.release_repository import ROOT, Repository, git

LAST, NEXT = "96.1.0", "96.2.0"
MANIFEST = ".github/release-please-manifest.json"
WORKFLOWS = ".github/workflows"
SUBMODULE = "abad1dea" * 5
UNGUARDED = f"git diff --no-ext-diff v{LAST} {{commit}} -- .github"


def readme_block(section: str, holding: str, commit: str = "") -> str:
    """The one block of README's section that holds this text, for the test's versions."""
    text = (ROOT / "README.md").read_text().partition(f"\n### {section}\n")[2]
    text = text.replace("0.3.0", LAST).replace("0.4.0", NEXT)
    blocks = re.findall(r"^( *)```bash\n(.*?)^\1```", text, re.DOTALL | re.MULTILINE)
    (found,) = [block for _, block in blocks if holding in block]
    return textwrap.dedent(found).replace("<commit>", commit)


def reading() -> str:
    return readme_block("Cutting one", "git log -p")


class Hostile(Repository):
    """What a release holds that nobody read, and names that lead elsewhere."""

    def __init__(self, folder: Path) -> None:
        super().__init__(folder, released="96.0.1")
        # Prints what the reader's pager is given.
        (self.bin / "less").write_text("#!/bin/sh\nexec cat\n")
        (self.bin / "less").chmod(0o755)
        self.commit("docs: a note", {".github/note.txt": "on: push  # renamed\n" * 9})
        self.clean = self.release_commit(LAST)
        self.tag(LAST)
        (self.path / WORKFLOWS).mkdir()
        self._hide_contents()
        self.released = self.release_commit(NEXT)
        self._take_names()

    def _hide_contents(self) -> None:
        self.commit(
            "chore: attributes",
            {
                ".gitattributes": f"{WORKFLOWS}/attribute.yml -diff\n"
                f"{WORKFLOWS}/textconv.yml diff=short\n",
                ".gitmodules": '[submodule "held"]\n\tpath = .github/held\n'
                "\turl = https://example.com/held\n\tignore = all\n",
            },
        )
        # The reader's own settings, which an attribute can point at a file.
        git(self.path, "config", "diff.short.textconv", "true")
        git(self.path, "config", "diff.external", "true")
        self.commit(
            "ci: a word",
            {
                f"{WORKFLOWS}/plain.yml": "on: push  # plain\n",
                f"{WORKFLOWS}/attribute.yml": "on: push  # attribute\n",
                f"{WORKFLOWS}/textconv.yml": "on: push  # textconv\n",
                f"{WORKFLOWS}/binary.yml": "on: push  # binary\n#\0\n",
                f"{WORKFLOWS}/escape.yml": "\x1b[8mon: push  # escape\x1b[0m\n",
                f"{WORKFLOWS}/return.yml": "on: push  # return\r# nothing here\n",
            },
        )
        git(self.path, "mv", ".github/note.txt", f"{WORKFLOWS}/renamed.yml")
        self.commit("docs: the note moves")
        (self.path / ".github" / "held").mkdir()
        held = f"160000,{SUBMODULE},.github/held"
        git(self.path, "update-index", "--add", "--cacheinfo", held)
        self.commit("chore: a submodule")
        # Its run waits for the approval; main no longer has it.
        self.commit("ci: x", {f"{WORKFLOWS}/reverted.yml": "on: push  # reverted\n"})
        git(self.path, "revert", "--no-edit", "HEAD")
        git(self.path, "push", "--quiet", "origin", "main")

    def _take_names(self) -> None:
        origin = self.path.parent / "origin"
        git(self.path, "tag", "nightly", self.clean)
        git(origin, "tag", "nightly", self.released)
        for name in (self.released[:7], self.released[:8], "main", "origin/main"):
            git(origin, "tag", name, self.clean)
        for name in (f"v{LAST}", f"tags/v{LAST}", f"v{NEXT}"):
            git(origin, "branch", name, self.clean)
        # Every one of them is in the reader's checkout, from an earlier fetch.
        self.run("git", "fetch", "--quiet", "--tags", "origin")

    def shown(self, command: str, folder: str = ".") -> str:
        ran = self.run("bash", "-c", f"cd {folder}\n{command}")
        return ran.stdout


@pytest.fixture(scope="module")
def hostile(tmp_path_factory: pytest.TempPathFactory) -> Hostile:
    return Hostile(tmp_path_factory.mktemp("hostile"))


# --- Reading what changed --------------------------------------------------------


@pytest.mark.parametrize(
    ("hidden", "command"),
    [
        ("# plain", f"git diff v{LAST} {{short}} -- .github"),
        ("# plain", f"git diff v{LAST} origin/main -- .github"),
        ("# plain", f"git fetch -q origin main; git diff v{LAST} FETCH_HEAD"),
        ("# plain", f"cd docs; {UNGUARDED}"),
        ("# plain", f"git diff v{LAST} {{commit}} -- .github"),
        ("# attribute", UNGUARDED),
        ("# textconv", UNGUARDED),
        ("# binary", UNGUARDED),
        ("# renamed", UNGUARDED),
        ("# reverted", UNGUARDED),
        (SUBMODULE, UNGUARDED),
    ],
    ids=[
        "a tag named as the short hash",
        "a tag named origin/main",
        "a tag named main",
        "from a subfolder",
        "an external diff",
        "an attribute",
        "an attribute and textconv",
        "a NUL byte",
        "a rename",
        "merged and reverted",
        "an ignored submodule",
    ],
)
def test_the_readmes_reading_shows_what_a_plainer_command_hides(
    hostile, hidden, command
):
    plainer = command.format(commit=hostile.released, short=hostile.released[:7])

    assert hidden not in hostile.shown(plainer)
    assert hidden in hostile.shown(reading())
    assert hostile.shown(reading(), folder="docs") == hostile.shown(reading())


def test_what_is_read_cannot_steer_the_terminal(hostile):
    """Hidden by a colour, or written over after a carriage return."""
    plainer = f"git diff --no-ext-diff --text v{LAST} {hostile.released} -- .github"
    assert "\x1b[8mon: push  # escape" in hostile.shown(plainer)
    assert "# return@# nothing" in hostile.shown(f"{plainer} | tr '\\r' @")

    shown = hostile.shown(reading())

    assert "+^[[8mon: push  # escape" in shown
    assert "# return^M# nothing" in shown
    assert not set(shown) & {"\x1b", "\0"}


def test_the_reading_shows_nothing_when_the_checkout_has_another_tag(tmp_path):
    repository = Hostile(tmp_path)
    git(repository.path, "tag", "--force", f"v{LAST}", f"{repository.released}~1")

    result = repository.run("bash", "-c", reading())

    assert "would clobber existing tag" in result.stderr
    assert result.stdout == ""


# --- Making the tag by hand ------------------------------------------------------


def test_the_readmes_tag_by_hand_is_on_the_commit_that_was_read(tmp_path):
    repository = Hostile(tmp_path)
    plainer = f"git log -1 --format=%h origin/main -- {MANIFEST}"
    assert not repository.released.startswith(repository.shown(plainer).strip())
    repository.commit("feat: merged after it", {"README.md": "x"})

    read = repository.shown(reading())
    number = read.index(f'+  ".": "{NEXT}"')
    commit = re.findall(r"^[0-9a-f]{40}$", read[:number], re.MULTILINE)[-1]
    result = repository.run(
        "bash", "-e", "-c", readme_block("Cutting one", "git tag -a", commit)
    )

    assert result.returncode == 0, result.stderr
    assert repository.on_origin(f"refs/tags/v{NEXT}^{{commit}}") == repository.released


@pytest.mark.parametrize("branch", [f"take-back-v{NEXT}", f"v{NEXT}-never-published"])
def test_the_readmes_number_taken_back_starts_from_main(tmp_path, branch):
    repository = Hostile(tmp_path)
    assert git(repository.path, "rev-parse", "origin/main") == repository.clean
    repository.commit("feat: merged after it", {"README.md": "x"})
    main = repository.head()

    result = repository.run(
        "bash", "-e", "-c", readme_block("Cutting one", f"chore/{branch} ")
    )

    assert result.returncode == 0, result.stderr
    assert git(repository.path, "rev-parse", "HEAD^") == main
    assert f'"{LAST}"' in (repository.path / MANIFEST).read_text()


# --- What is given to copy -------------------------------------------------------


def test_no_command_or_address_of_a_release_uses_a_name_that_can_be_taken():
    readme = (ROOT / "README.md").read_text()
    cutting = readme.partition("\n### Cutting one\n")[2].partition("\n### ")[0]

    assert "/compare/" not in cutting
    assert "%h" not in cutting
    assert re.findall(r"(?<!refs/remotes/)origin/main", cutting) == []
