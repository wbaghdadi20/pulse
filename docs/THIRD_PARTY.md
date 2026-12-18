# Third-party software in Pulse

What Pulse distributes, the licences of the third-party software in it, what those
licences ask of whoever distributes it, and how this list stays current. This is an
engineering reading for the team that takes Pulse over; acksession's legal advisers
confirm it.

Pulse's own code has no licence yet: ownership and licensing are settled with
acksession before handover. Nothing below chooses one, and nothing found forces one
on Pulse's code.

## What Pulse distributes

| Artefact | Built from | Published |
|---|---|---|
| The `pulse` image (api, worker, scheduler, beat and deliveries run it) | `Dockerfile`: `python:3.14-slim` by digest, the packages of `requirements.txt` in `/venv`, Pulse's code | `ghcr.io/<owner>/<repo>` by `.github/workflows/release.yml` |
| The `pulse-backup` image | `backup/Dockerfile`: `postgres:16` by digest, Debian's `python3`, `python3-pytest` and `openssh-client`, restic built from source | `ghcr.io/<owner>/<repo>-backup`, same workflow |
| The source repository | this repository | wherever acksession hosts it |

The compose files also pull images Pulse does not build or redistribute (below,
_Pulled, not redistributed_).

## Python packages in the `pulse` image

The 51 packages pinned in `requirements.txt`, by the licence their metadata
declares. Each ships its licence file in its `dist-info` directory, which the image
keeps (`/venv/lib/python3.14/site-packages/<package>-<version>.dist-info/`).

| Licence | Packages |
|---|---|
| MIT, MIT-0 | anyio, argon2-cffi, argon2-cffi-bindings, attrs, cffi (MIT-0), click-didyoumean, click-repl, django-tenants, gunicorn, h11, inflection, jsonschema, jsonschema-specifications, PyJWT, pyotp, PyYAML, redis (the client), referencing, rpds-py, six, tenant-schemas-celery, tzlocal, wcwidth, whitenoise |
| BSD (2- or 3-clause) | amqp, asgiref, billiard, celery, click, click-plugins, Django, djangorestframework, drf-spectacular, drf-spectacular-sidecar, httpcore, httpx, idna, kombu, prompt_toolkit, pycparser, python-json-logger, sqlparse, vine |
| Apache-2.0 or BSD, the distributor's choice | cryptography, packaging, uritemplate |
| Apache-2.0 and BSD-3-Clause, both | python-dateutil |
| PSF-2.0 | typing_extensions |
| MPL-2.0 (copyleft per file) | certifi |
| LGPL-3.0-only (weak copyleft) | psycopg, psycopg-binary |

python-dateutil's licence file puts its changes since 2017-12-01 under Apache-2.0
and all of its code under BSD-3-Clause: both notices apply, not one of them.

`tests/test_third_party.py` fails when a package of `requirements.txt` is not named
in this table in the row of the licence it declares, when it declares a licence the
test does not know, or when the table names a package `requirements.txt` no longer
pins. A new package or a licence change is therefore looked at and written here in
the same pull request.

Inside those packages, each with its own licence file:

- **psycopg-binary** bundles, in `psycopg_binary.libs/`: libpq (PostgreSQL
  Licence), OpenSSL 3 (Apache-2.0), MIT Kerberos (MIT-style), OpenLDAP's libldap and
  liblber (OpenLDAP Public Licence), Cyrus SASL's libsasl2 (BSD-style; its licence
  asks for the attribution below), libxcrypt and keyutils (LGPL-2.1 or later).
- **cryptography** links OpenSSL statically (Apache-2.0); **rpds-py** is built from
  Rust crates (MIT or Apache-2.0).
- **drf-spectacular-sidecar** carries Swagger UI (Apache-2.0), which the `/docs`
  page loads from `/static/drf_spectacular_sidecar/`, and Redoc (MIT), which the
  image leaves out of `/static` (`--ignore 'drf_spectacular_sidecar/redoc/*'`): it
  stays in `/venv`, unserved.
- **djangorestframework**'s static files (Bootstrap 3, jQuery 3.7.1, Font Awesome 4:
  MIT, fonts SIL OFL 1.1; google-code-prettify: Apache-2.0) are collected into
  `/static`, and WhiteNoise serves them to anyone at `/static/rest_framework/`. No
  page of Pulse loads them: the API renders JSON only, and `collectstatic` leaves
  out every `.html` file.
- **Django**'s admin scripts (jQuery, Select2, XRegExp: MIT) stay in `/venv`; the
  admin is not installed.

No runtime package ships an Apache-2.0 `NOTICE` file.

Two of Pulse's own files are adapted from drf-spectacular (BSD-3-Clause):
`core/static/core/swagger_ui.css` and `core/templates/core/swagger_ui.js`. Its
copyright notice and licence are in the image with the package
(`drf_spectacular-<version>.dist-info/licenses/LICENSE`).

This product includes software developed by Computing Services at Carnegie Mellon
University (http://www.cmu.edu/computing/), in Cyrus SASL, inside psycopg-binary.

## The images' base layers

- **`pulse`**: `python:3.14-slim`, Debian 13 and CPython 3.14 (PSF-2.0,
  `/usr/local/lib/python3.14/LICENSE.txt`). Every Debian package keeps its licence in
  `/usr/share/doc/<package>/copyright`. Many are GPL or LGPL (bash, coreutils, the C
  library and others).
- **`pulse-backup`**: `postgres:16`, Debian and PostgreSQL 16 (PostgreSQL Licence),
  with `python3`, `python3-pytest` and `openssh-client` from Debian, each with its
  `/usr/share/doc/<package>/copyright`.
- **restic** in `pulse-backup` (BSD-2-Clause), built from its release's source with
  Go (whose standard library, compiled in, is BSD-3-Clause) and the Go modules its
  `go.mod` lists: mostly BSD, MIT and Apache-2.0, and `hashicorp/golang-lru` under
  MPL-2.0. Their licence files are in the image, in `/usr/share/doc/restic/`:
  restic's `LICENSE`, Go's as `go/LICENSE`, and each module's under `modules/` by its
  module path, collected by `backup/Dockerfile` from every module `go mod vendor`
  takes. That is a little more than the Linux binary holds: `go mod vendor` also
  takes the modules restic needs only on Windows or in its tests, so the folder
  carries their licences too. To list them in an image, on any machine with Docker:

  ```
  docker run --rm --entrypoint find ghcr.io/<owner>/<repo>-backup:v<version> /usr/share/doc/restic -type f
  ```

## Pulled, not redistributed

The compose files name these images by digest; Docker pulls them from Docker Hub.
Pulse does not build or publish them.

| Image | Licence | Note |
|---|---|---|
| `postgres:16` | PostgreSQL Licence, with Debian | also the base of `pulse-backup`, which is redistributed |
| `redis:7` (7.4) | RSALv2 or SSPLv1 | source-available, not an open-source licence. RSALv2 forbids offering Redis itself to third parties as a managed service; Pulse uses it internally as a queue and cache. Whether that suits acksession's use is acksession's decision. For reference: Redis up to 7.2 and its fork Valkey are BSD-3-Clause, and Redis 8 adds an AGPLv3 option |
| `caddy` (the `proxy` profile) | Apache-2.0 | |
| `axllent/mailpit` (the `demo` profile) | MIT | development only |

## What the licences ask of whoever distributes the images

- **Permissive licences** (MIT, BSD, Apache-2.0, PSF, PostgreSQL, OpenLDAP): keep the
  copyright notices and licence texts with the software. The images keep them (the
  paths above).
- **LGPL** (psycopg, psycopg-binary, and libxcrypt and keyutils inside it): used
  unmodified, as separate libraries that can be replaced, which the LGPL allows in a
  product under any licence. Whoever gives the image to someone else offers them the
  corresponding source: the PyPI source distributions of the pinned versions.
- **MPL-2.0** (certifi; golang-lru in restic): used unmodified. Keep the licence and
  say where the source is: PyPI for certifi, the module's repository at the version
  restic's `go.mod` pins.
- **GPL and LGPL Debian packages** in the base layers: whoever gives the images to
  someone else must be able to provide the corresponding source of those package
  versions. Debian publishes it; each release's SBOM lists the exact versions.
- **Redis**: a condition on use, not a notice (above).

Using the images inside acksession is not distribution. Who distributes them after
handover, and to whom, is acksession's decision, and decides whether the source
offers above apply.

## Keeping this list current

- **Exact versions per release**: each release attaches an SBOM and provenance to
  both images (`release.yml`, `sbom: true`, `provenance: mode=max`). Read a
  published image's SBOM, on any machine with Docker and access to the registry:

  ```
  docker buildx imagetools inspect --format '{{ json .SBOM }}' ghcr.io/<owner>/<repo>:v<version>
  ```

  It prints the image's SPDX document: every Debian and Python package with its
  version and, where the package states one, its declared licence (`NOASSERTION`
  where it does not). `ghcr.io/<owner>/<repo>` is the `pulse` image; add
  `-backup` to the name for the backup image, published from the first release
  after v0.2.0. `v<version>` is the release's tag, as in `v0.2.0`.
- **Python packages**: `tests/test_third_party.py` (above) holds the licences
  reviewed here; a dependency bump that keeps its licence passes it.
- **restic and its modules**: a restic upgrade in `backup/Dockerfile` collects the
  new modules' licences on its own; a new licence family among them is found in the
  SBOM.
- **Base images and pulled images**: a new major version (Debian, PostgreSQL, Redis,
  Caddy) is a reason to read this file again. Dependabot never offers a new Redis
  major for that reason (README, _Continuous integration_).
