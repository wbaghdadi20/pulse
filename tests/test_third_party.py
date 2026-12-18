"""Every package of requirements.txt is named in docs/THIRD_PARTY.md's table, in the
row of the licence it declares: a new package, or a package whose licence changes, is
reviewed and written there before it ships."""

import re
from importlib import metadata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
REQUIREMENTS = ROOT / "requirements.txt"
THIRD_PARTY = ROOT / "docs" / "THIRD_PARTY.md"
TABLE_HEADING = "## Python packages in the `pulse` image"

# A licence as the packages' metadata declares it, and the row of the table it
# belongs in.
ROW_OF_LICENCE = {
    "MIT": "MIT, MIT-0",
    "MIT License": "MIT, MIT-0",
    "MIT-0": "MIT, MIT-0",
    "BSD License": "BSD (2- or 3-clause)",
    "BSD-2-Clause": "BSD (2- or 3-clause)",
    "BSD-3-Clause": "BSD (2- or 3-clause)",
    "Apache-2.0 OR BSD-2-Clause": "Apache-2.0 or BSD, the distributor's choice",
    "Apache-2.0 OR BSD-3-Clause": "Apache-2.0 or BSD, the distributor's choice",
    "BSD 3-Clause OR Apache-2.0": "Apache-2.0 or BSD, the distributor's choice",
    "PSF-2.0": "PSF-2.0",
}
# Reviewed one package at a time, because the declared licence alone does not say
# what a distributor owes: the declared licence, and its row.
ONE_BY_ONE = {
    "certifi": (
        "Mozilla Public License 2.0 (MPL 2.0)",
        "MPL-2.0 (copyleft per file)",
    ),
    "psycopg": ("LGPL-3.0-only", "LGPL-3.0-only (weak copyleft)"),
    "psycopg-binary": ("LGPL-3.0-only", "LGPL-3.0-only (weak copyleft)"),
    # Its classifiers read like a choice; its licence file says both apply.
    "python-dateutil": (
        "Apache Software License, BSD License",
        "Apache-2.0 and BSD-3-Clause, both",
    ),
}


def canonical(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def runtime_packages() -> list[str]:
    pinned = (re.match(r"([A-Za-z0-9_.-]+)==", line) for line in REQUIREMENTS.open())
    return [found[1] for found in pinned if found]


def declared_licence(package: str) -> str:
    """The SPDX expression if the package gives one, else its licence classifiers,
    else the first line of its free-text licence field."""
    meta = metadata.metadata(package)
    if expression := meta.get("License-Expression"):
        return expression
    classifiers = sorted(
        c.removeprefix("License :: ").removeprefix("OSI Approved :: ")
        for c in meta.get_all("Classifier") or []
        if c.startswith("License :: ")
    )
    if classifiers:
        return ", ".join(classifiers)
    return (meta.get("License") or "").strip().partition("\n")[0]


def documented_rows() -> list[tuple[str, list[str]]]:
    """The table's rows: a licence, and the packages named in it, canonical."""
    _, _, section = THIRD_PARTY.read_text().partition(TABLE_HEADING)
    rows = []
    for line in section.splitlines():
        if line.startswith("## "):
            break
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) != 2 or cells[0] == "Licence" or set(cells[0]) <= {"-"}:
            continue
        names = [re.sub(r"\s*\(.*\)$", "", name) for name in cells[1].split(",")]
        rows.append((cells[0], [canonical(name.strip()) for name in names]))
    return rows


@pytest.mark.parametrize("package", runtime_packages())
def test_every_runtime_package_is_in_the_row_of_its_licence(package):
    licence = declared_licence(package)
    if package in ONE_BY_ONE:
        expected, row = ONE_BY_ONE[package]
        assert licence == expected, f"{package} now declares {licence!r}: review it"
    else:
        row = ROW_OF_LICENCE.get(licence, "")
        assert row, (
            f"{package} declares {licence!r}: review it, then name it in"
            " docs/THIRD_PARTY.md and add its licence to this test"
        )

    rows_naming_it = [
        label for label, names in documented_rows() if canonical(package) in names
    ]
    assert rows_naming_it == [row], (
        f"docs/THIRD_PARTY.md must name {package} once, in the row {row!r}"
    )


def test_the_table_names_only_runtime_packages():
    named = [name for _, names in documented_rows() for name in names]
    pinned = {canonical(package) for package in runtime_packages()}

    assert named
    assert sorted(set(named) - pinned) == []


def test_every_package_reviewed_one_by_one_is_still_a_runtime_package():
    assert set(ONE_BY_ONE) <= set(runtime_packages())
