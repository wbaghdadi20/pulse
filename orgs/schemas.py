"""An organization's schema is named after its integer id, so either gives the other
without a query: docs/adr/0033-organization-identity-and-slug-lifecycle.md."""

PREFIX = "org_"


def schema_name(organization_id: int) -> str:
    return f"{PREFIX}{organization_id}"


def organization_id_of(schema: str) -> int | None:
    """The id back from an organization's schema name; None for any other schema
    (public, the template)."""
    digits = schema.removeprefix(PREFIX)
    # isdigit() alone takes "²" and "١"; the round trip below refuses "org_017".
    if digits == schema or not digits.isascii() or not digits.isdigit():
        return None
    organization_id = int(digits)
    return organization_id if schema == schema_name(organization_id) else None
