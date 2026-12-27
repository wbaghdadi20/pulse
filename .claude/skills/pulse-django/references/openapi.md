# OpenAPI (ADR 0028)

## Writing the operation

- A module-level `extend_schema(...)` in the app's `openapi.py`, named `<resource>_<action>` (`monitors/openapi.py`
  `monitors_list`), with `operation_id`, `summary`, `description`, `tags`, `parameters`, every status the method can
  answer and at least one example. It decorates the view method.
- Tenant routes: `parameters=[*TENANT_PARAMETERS, ...]` and `**TENANT_ERRORS` from `orgs/openapi.py` (slug, token
  errors, the shared 404). Role refusals: `openapi.role_refused("...")` where a key may act; for an action in `KEY_NEVER`,
  `ROLE_NOT_ALLOWED`, or `ROLE_OR_REAUTH` with `sensitive(...)` (both already include `key_not_allowed`).
- Errors through `core/openapi.py`: `field_errors(...)` for a 400, `error(...)` for `{"detail"}`, `coded_error(...)`
  for a 403 with `code`, `limit_reached(...)` for an organization limit's 409. A tenant operation that does not use
  `TENANT_ERRORS` takes `**openapi.TENANT_TOKEN_ERRORS`, not `TOKEN_ERRORS`. Examples import the real message constants, so a changed message changes the schema.
- Don't list 405, 415 or 500: `config/api_description.py` describes them once.
- An answer a view builds as a dict gets a serializer that only documents it (`core/serializers.py`
  `HealthSerializer`).
- Example data is made up: `acme`, `owner@acme.example`, hosts under `.example`, tokens as `eyJ...`
  (`test_the_examples_hold_made_up_values_only` refuses real-looking ones).

## Regenerating `docs/openapi.yaml`

In the checkout the dev stack runs from: `make openapi`. In any other checkout never `make openapi` (the `api`
container mounts the stack's checkout and rewrites its file); with the environment of `pulse-testing` running.md:

```bash
python manage.py spectacular --file docs/openapi.yaml --validate --fail-on-warn
```

Commit the file in the same PR; CI regenerates it and fails on a diff.

## Pitfalls

- A view with no `extend_schema` is a warning, and `--fail-on-warn` fails. A view with `serializer_class` but no
  decorator is described silently and wrongly; `tests/core/test_openapi.py` is the second net.
- A `TextChoices` used by two fields, or two choice sets on fields with the same name, needs an entry in
  `SPECTACULAR_SETTINGS["ENUM_NAME_OVERRIDES"]`, or the enum names change (and every client's generated types).
- drf-spectacular documents every PATCH body as partial. A PATCH whose body must be whole mixes in
  `core.serializers.WholeOnPatch`.
- A list a body takes is a `core.serializers.CountedListField` with a `max_length`: DRF's own counts the items after
  it has checked each.
- The hooks in `core/openapi.py`, and `apikeys/openapi.py`'s `key_auth_in_organizations_only` (adds `apiKeyAuth`
  under `/t/<slug>/`), reorder answers, turn `oneOf` into `anyOf`, mark answer fields required and drop
  unused components: a surprising diff in `docs/openapi.yaml` often comes from them. A field some answers leave
  out stays optional when its serializer says so: `@extend_schema_serializer(extensions={SOMETIMES_ABSENT: [...]})`
  (`accounts.serializers.LoginRefusedSerializer`). Prefer that to a `PolymorphicProxySerializer` on an answer
  clients already read: oasdiff reports the `anyOf` as breaking.
- `SPECTACULAR_SETTINGS["VERSION"]` is the next release; `make release-check TAG=vX.Y.Z` compares it with the tag.
