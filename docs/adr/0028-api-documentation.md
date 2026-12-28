# 28. API documentation generated from the code, committed, checked by CI, public, with no CDN

- Status: accepted, amended 2026-11-25 (after review; ReDoc removed)
- Date: 2026-11-25 (API documentation)

## Context

The API was described only in the README: prose and curl examples. Field limits,
error bodies and which calls need a token were spread over the README, the ADRs
and the code, and nothing checked that they agreed. Most of phase 2's endpoints are
still to come, and each needs documenting when it is built.

## Options settled before this record

| Option | Gives | Costs |
| --- | --- | --- |
| **drf-spectacular** | OpenAPI 3 from the views and serializers; model validators become limits (`interval_s` 10 to 86,400); its `spectacular` command validates the schema and can fail on any warning | an annotation (`extend_schema`) on every view method, since Pulse's views are plain `APIView`s |
| drf-yasg | the same idea | Swagger 2.0 only |
| A hand-written YAML file | full control | nothing keeps it equal to the code |

| Where the schema lives | Gives | Costs |
| --- | --- | --- |
| Served only | nothing to commit | an API change is invisible in a pull request's diff |
| **Generated, committed as `docs/openapi.yaml`, and checked** | every API change shows in the diff; CI generates it again and fails on a difference | `make openapi` after changing an endpoint |

| Who may read the docs | Gives | Costs |
| --- | --- | --- |
| Logged in only | routes hidden from strangers | an integrator cannot read them before having an account; Swagger UI's Authorize needs the page first; the same schema is in the repository anyway |
| **Public** | anyone can read how to use the API | anyone can list the routes, as the repository already lets them |

| Where Swagger UI's and ReDoc's files come from | Gives | Costs |
| --- | --- | --- |
| A CDN (jsDelivr, drf-spectacular's default) | nothing to serve | a script from another origin runs on the page where the Bearer token is typed; the pages need the internet |
| **Pulse, from `drf-spectacular-sidecar`, served by WhiteNoise** | only Pulse's own scripts run on the page; works offline | two packages, `collectstatic` in the image build, 38 MB more in the image |

## Options decided while building it

| Making `manage.py spectacular` see `/t/{slug}/` | Gives | Costs |
| --- | --- | --- |
| `--urlconf config.urls_schema` in `make openapi` and CI | no code | the command as drf-spectacular documents it, typed by hand, describes the tenant routes without their prefix |
| **A generator that defaults to `SERVE_URLCONF`** | `/schema`, `make openapi` and CI describe the same routes from one setting | a five-line class |

| ReDoc under a CSP | Gives | Costs |
| --- | --- | --- |
| `style-src 'unsafe-inline'` | robust across ReDoc versions | any injected style applies on the page |
| A nonce per answer, handed to ReDoc | narrow | covers styled-components only: perfect-scrollbar's stylesheet is added before ReDoc can be given the nonce |
| **The two inline styles allowed by their hash, and `worker-src blob:`** | the narrowest policy under which it loads, measured in Chrome | the hashes belong to one sidecar version; a test pins it |
| No ReDoc | no hashes, no logo request | the ticket asks for it |

| Swagger UI's start-up script | Gives | Costs |
| --- | --- | --- |
| drf-spectacular's | no file of ours | it renders a CSRF token: a `csrftoken` cookie on `/docs?script`, and an `X-CSRFTOKEN` header on every POST from the page, for an API that uses no cookies |
| **Pulse's own, eight lines** | no cookie, nothing but Swagger UI and its settings | a file to compare on a drf-spectacular upgrade; a test pins the version |

| Building the schema | Gives | Costs |
| --- | --- | --- |
| **On every request to `/schema`** (drf-spectacular's way) | nothing to invalidate | about 20 ms per answer, bounded by the rate limit |
| Kept in the process after the first | no cost after the first | one more piece of state per process; it matters only if `/schema` is called far more than 60 times a minute per address |

## Decision

- drf-spectacular builds the schema. `core/openapi.py` holds what every operation
  shares: the error answers in Pulse's real shapes (`{"<field>": ["<message>"]}` for
  a 400, `{"detail": "<message>"}` otherwise), the token's errors and headers, and
  the generator. `orgs/openapi.py` adds the `slug` parameter and the 404 of every
  `/t/<slug>/` operation. Each app's `openapi.py` documents its views; each view
  method carries its decorator. The answers views build as dicts are described by
  serializers that shape nothing.
- Each operation lists the errors it can answer. 405, 415 and 500 can come from
  any of them and are described once, in the API's description
  (`config/api_description.py`).
- `config/urls_schema.py` is the URLconf the schema is built from: the public routes,
  and the tenant routes under `t/<slug>/`. Requests never use it.
- `make openapi` writes `docs/openapi.yaml`; CI's step "API schema is current"
  generates it again with `--validate --fail-on-warn` and diffs it. A plain
  `APIView` without `extend_schema` is a warning there. A view with a
  `serializer_class` is described without one, silently, so
  `tests/core/test_openapi.py` is the second net: every operation has a summary,
  a description, an example, its listed id and errors; every route and method is
  in the schema; every example and 21 real answers are valid against it.
- Postprocessing hooks shape the output for clients: answers in the order of their
  status; a `oneOf` without a discriminator becomes `anyOf` (the two kinds of
  monitor page overlap, and `oneOf` would call a limit/offset page invalid); every
  field of a model that answers refer to is required, since Pulse always sends it;
  models nothing refers to are dropped.
- `/schema`, `/docs` and `/redoc` need no token and read none. They count against
  the per-address rate limit. Errors and `OPTIONS` answer JSON, as elsewhere.
- WhiteNoise serves `/static/` right after `SecurityMiddleware`, without
  `Access-Control-Allow-Origin`, and `collectstatic` leaves out HTML files: a page
  served from there would have none of the docs pages' CSP.
- The pages' CSP lets in scripts, styles, fonts and images from Pulse only, lets
  the page call Pulse only, and forbids framing; `/redoc` adds what the table above
  says. drf-spectacular's templates are extended so their inline styles are files
  and ReDoc's page loads no Google Fonts. `persistAuthorization` is off: a reload
  forgets the token.
- From here on, a pull request that adds or changes an endpoint updates its
  annotations, examples and `docs/openapi.yaml` (docs/DEVELOPMENT.md, _Changing the API_).

## Consequences

- ReDoc 2.5.4 always loads its maker's logo from `https://cdn.redoc.ly`; no option
  turns it off. The CSP blocks it, so nothing leaves Pulse's origin and the logo is
  not shown, and Chrome's console shows one line for it: `Loading the image
  'https://cdn.redoc.ly/redoc/logo-mini.svg' violates the following Content
  Security Policy directive: "img-src 'self' data:"`. Allowing that origin would
  silence the line and send every reader's address to Redocly.
- Request bodies are JSON only, in the API and in the schema (amendment below).
- `/static/` is served with WhiteNoise's defaults: no compression and no hashed
  file names, so a browser checks the files again after a minute.
- Measured from the runtime image on a laptop,
  `curl -s -o /dev/null -w '%{time_total}' localhost:8100/schema` printed 0.017 to
  0.020 s.
- Not done: webhooks in the schema; a generated client; versioned URLs; checking the
  answers of the whole test suite against the schema (only the schema tests' own
  21 calls are).

  > Decided on 2026-12-10: no versioned URLs ([ADR 0041](0041-releases-that-stay-compatible.md)).

## When to revisit

- A generated client, or a customer's tools, read the schema: then it is a contract
  tools trust, and every real answer should be checked against it in tests (21 are
  today).
- A second API version that must coexist with the first: one schema per version.
- An endpoint meant only for operators: the public `/docs` would list it, so it is
  left out of the schema or the docs go behind a token.
- `/schema`'s cost showing under load (about 20 ms an answer, ARCHITECTURE.md,
  known limits): serve the committed `docs/openapi.yaml` instead.

## Amended 2026-11-25 (after review)

### Request bodies: JSON only

DRF reads JSON, form-encoded and multipart bodies by default. The schema said JSON
only, and the API description promised a 415 for any other body, while the API
still read the other two.

| Option | Gives | Costs |
| --- | --- | --- |
| DRF's three parsers, the schema saying JSON (`PARSER_WHITELIST`) | `curl -d email=...` works | the docs and the API disagree; two more body formats to read and to test |
| **`DEFAULT_PARSER_CLASSES` = JSON only** | the API does what the docs say, with no setting for the docs; less input to read | a form or multipart body answers 415: a client that sent one breaks |

- No client of Pulse sends a form: the README's examples, the make targets, the CI
  smoke test, the load test and the live status page send JSON or no body, and no
  planned endpoint takes a form or a file.
- A request without a body (`GET`, `DELETE`, "check now") is unchanged: DRF parses
  only when a view reads the body.
- `TEST_REQUEST_DEFAULT_FORMAT` is `json`, so DRF's test client sends what clients
  must send; a test that wants another format names it.
- `tests/core/test_request_bodies.py`: JSON read, malformed JSON 400, a form and a
  multipart body 415 with nothing created, requests without a body as before.

When to revisit: an endpoint that takes a file (an import, an avatar) or an inbound
callback from a service that posts forms (Slack's interactive messages do). Add
that parser on that view only (`parser_classes`), not to the default.

### One check that `docs/openapi.yaml` is current

CI's step "API schema is current" and a test in `tests/core/test_openapi.py` made the
same comparison: the schema the code generates, without a warning, byte for byte
against the committed file.

| Option | Gives | Costs |
| --- | --- | --- |
| Both | the byte comparison and the warning check in `make test` too | one comparison in two places, to keep equal |
| The test alone | caught by the suite | does not run `--validate`; the README and the CI table tell developers to fix the CI step |
| **The CI step alone** | one place; it also validates the schema against the OpenAPI specification | locally, a schema warning or a difference in YAML formatting alone shows only after `make openapi` |

The test is removed. What only the tests check stays: that a view without
`extend_schema` is a warning (so the step can fail), that `/schema` serves the
committed file (`tests/core/test_docs_routes.py`, compared as parsed YAML, so a
stale file whose content differs still fails `make test`), every route and
operation, the examples, and the 21 real answers validated against the schema.

When to revisit: a stale file reaching `main` despite the step (the step skipped or
made optional), or developers asking for the warning check in `make test`.

### `docs/openapi.yaml` collapsed in pull-request diffs

| Option | Gives | Costs |
| --- | --- | --- |
| Shown like any file | an API change is in front of the reviewer | 100 to 350 generated lines per endpoint change, read before the source that caused them |
| **Collapsed (`.gitattributes`: `linguist-generated=true`)** | reviewers read `openapi.py` and the serializers first | the change is one click away, and easier to skip; the README asks reviewers to expand it when the contract changes |

When to revisit: a contract change (a field, a status, an error) merged unnoticed
because the file stayed collapsed.

### ReDoc removed

`/redoc` served the same schema as one long page to read. Swagger UI at `/docs`
shows the same operations, fields, errors and examples, and can try calls.

| Option | Gives | Costs |
| --- | --- | --- |
| Keep ReDoc (the ticket's choice) | a reading layout, with search | two style hashes in its CSP that belong to one sidecar version, `worker-src blob:`, a version-pinned test, and one console error on every visit: its logo from `cdn.redoc.ly`, which no option turns off and the CSP blocks |
| **Remove it** (the owner's decision) | one page, one CSP with no exception, no console error, 5 MB less in `/static` | no one-page reading view |

Removed: `RedocView` and its route, its template and stylesheet,
`REDOC_STYLE_HASHES` and the `worker-src blob:` exception, `REDOC_DIST`, the
sidecar version pin (it existed for the hashes), and ReDoc's files from
`collectstatic` (ADR 0019). `/redoc` answers the JSON 404 of any unknown path. The
ReDoc parts of the decision above (`/redoc` among the public pages, what its CSP
adds, its templates and fonts), its consequences, its CSP table and the logo line
no longer apply.

Adding it back takes: a view (`PageView` plus drf-spectacular's
`SpectacularRedocView`) and its route; `REDOC_DIST = "SIDECAR"`; its template with
the inline style moved to a file; the CSP hashes taken again from Chrome's console
for the installed sidecar version, with `worker-src blob:`, and a test pinning that
version; dropping the `--ignore` of its files; the route in the tenancy test and
in `PUBLIC` of the authentication test. About a day, mostly the browser check.

When to revisit: a developer or client asks for a reading layout (a printable or
searchable reference), or Swagger UI stops being enough for reading long schemas.

## Amended 2026-12-10: versioned URLs, and what the schema promises ([ADR 0041](0041-releases-that-stay-compatible.md))

"Not done: versioned URLs" is decided: no `/v1/` prefix. The API changes
additively within a version line, deprecations are marked in this schema
(`deprecated: true`, `x-sunset`) and in headers, and CI compares
`docs/openapi.yaml` with the last release's (oasdiff). A second version that must
coexist with the first, this ADR's own signal to revisit, is ADR 0041's too.
