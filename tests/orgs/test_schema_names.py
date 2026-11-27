"""An organization's schema is org_ and its id: either gives the other, and no slug
can name one (docs/adr/0033)."""

import pytest
from hypothesis import given
from hypothesis import strategies as st

from orgs import schemas, slugs


@given(st.integers(min_value=1, max_value=2**63 - 1))
def test_the_id_comes_back_from_its_schema_name(organization_id):
    assert schemas.organization_id_of(schemas.schema_name(organization_id)) == (
        organization_id
    )


def test_the_longest_id_fits_postgres_63_bytes():
    assert len(schemas.schema_name(2**63 - 1).encode()) <= 63


@pytest.mark.parametrize(
    "schema",
    [
        "public",
        "tenant_template",
        "pg_catalog",
        "org_acme",
        "org_acme_eu",
        "org_",
        "org_017",
        "org_-1",
        "org_1a",
        "org_١٢",
        "17",
    ],
)
def test_a_schema_that_is_no_organizations_has_no_id(schema):
    assert schemas.organization_id_of(schema) is None


@given(st.from_regex(slugs.PATTERN, fullmatch=True))
def test_no_slug_can_give_the_old_schema_name_of_an_id(slug):
    """Schemas were named org_<slug> before (orgs/migrations/0006): a slug starts with
    a letter, an id with a digit, so renaming one never meets the other."""
    assert schemas.organization_id_of("org_" + slug.replace("-", "_")) is None
