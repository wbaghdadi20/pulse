"""Fails a release whose tag is not the API version the docs show: v + info.version
of docs/openapi.yaml. release.yml runs it; before tagging, so can you:

    python .github/release_version.py v0.2.0
"""

import sys
from pathlib import Path

import yaml

SCHEMA = Path(__file__).resolve().parent.parent / "docs" / "openapi.yaml"


def mismatch(tag: str, schema: str) -> str | None:
    """Why `tag` cannot be released with this schema, or None if it can."""
    version = yaml.safe_load(schema)["info"]["version"]
    if tag == f"v{version}":
        return None
    return (
        f"The tag {tag} is not v{version}, the version in docs/openapi.yaml. Set "
        f'SPECTACULAR_SETTINGS["VERSION"] in config/settings.py, run make openapi, '
        f"merge, then tag (README, Releases, Cutting one)."
    )


def main(argv: list[str]) -> int:
    (tag,) = argv
    problem = mismatch(tag, SCHEMA.read_text())
    if problem:
        print(problem, file=sys.stderr)
        return 1
    print(f"{tag} is the API version in docs/openapi.yaml.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
