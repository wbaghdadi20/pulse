"""/t/<slug>/... runs in that organization's schema, everything else in public: why
Pulse's own and not django-tenants' middleware, docs/adr/0026-schema-per-tenant.md."""

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from types import ModuleType, SimpleNamespace

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.urls import is_valid_path
from django_tenants.urlresolvers import get_subfolder_urlconf
from django_tenants.utils import schema_context  # noqa: TID251

from core import logs
from core.views import not_found

from . import lookup, slugs
from .tenancy import PUBLIC_SCHEMA, identity_of, in_public, request_schema

log = logging.getLogger(__name__)

PREFIX = f"/{settings.TENANT_SUBFOLDER_PREFIX}/"
# How long a process routes a slug without reading it again (docs/adr/0033).
SLUG_CACHE_SECONDS = 300

clock: Callable[[], float] = time.monotonic


@dataclass(frozen=True)
class _Tenant:
    served: logs.ServedOrganization
    # The tenant URLs under /t/<slug>/, built once per slug: Django keeps a resolver
    # for every URLconf object it is given, for ever.
    urlconf: ModuleType
    read_at: float

    @property
    def schema_name(self) -> str:
        return self.served.schema_name


_known: dict[str, _Tenant] = {}


def forget_for_tests(keep: Iterable[str] = ()) -> None:
    """Test hook: organizations made in a test go with its transaction."""
    for slug in set(_known) - set(keep):
        del _known[slug]


def refresh_for_tests(slugs_kept: Iterable[str]) -> None:
    """Test hook: these entries count as read just now, however long a run lasts."""
    now = clock()
    for slug in slugs_kept:
        if slug in _known:
            _known[slug] = replace(_known[slug], read_at=now)


def slug_in(path: str) -> str | None:
    if not path.startswith(PREFIX):
        return None
    return path[len(PREFIX) :].split("/", 1)[0]


def tenant_for(slug: str) -> _Tenant | None:
    known = _known.get(slug)
    if known is not None and clock() - known.read_at < SLUG_CACHE_SECONDS:
        return known
    # Checked first: a slug that cannot exist costs no query.
    if slugs.problem(slug) is not None:
        return None
    with in_public():
        org = lookup.routable(slug)
    if org is None:
        _known.pop(slug, None)
        return None  # not remembered: unknown slugs would grow the dict forever
    tenant = _Tenant(
        served=identity_of(org),
        urlconf=known.urlconf
        if known is not None
        else get_subfolder_urlconf(SimpleNamespace(domain_subfolder=slug)),
        read_at=clock(),
    )
    _known[slug] = tenant
    return tenant


class TenantMiddleware:
    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        slug = slug_in(request.path)
        if slug is None:
            request.urlconf = settings.PUBLIC_SCHEMA_URLCONF
            with schema_context(PUBLIC_SCHEMA):
                return self.get_response(request)
        tenant = tenant_for(slug)
        if tenant is None:
            # Answered, not raised: with DEBUG on, Django would answer a raised
            # Http404 with its HTML page.
            return not_found(request)
        # Read by authentication and IsMember: which organization the request is for.
        request.tenant_schema = tenant.schema_name  # type: ignore[attr-defined]
        # Until the request is over, Django's own lines after this middleware
        # included: core.middleware clears it with the request id.
        logs.organization.set(tenant.served)
        request.urlconf = tenant.urlconf  # type: ignore[assignment]  # a module works too
        # Entered afresh, as on the new connection of every request in production;
        # afterwards the connection goes back to the schema it was in.
        with schema_context(tenant.schema_name):
            response = self.get_response(request)
        if (
            response.status_code == 404
            and not request.path.endswith("/")
            and is_valid_path(f"{request.path_info}/", request.urlconf)
            and lookup.no_longer_served(request)
        ):
            # The URLs an unknown slug is matched against: with the organization's,
            # CommonMiddleware would answer 301 to the path with its slash
            # (docs/adr/0061).
            request.urlconf = settings.ROOT_URLCONF
            return not_found(request)
        return response

    def process_exception(
        self, request: HttpRequest, exception: Exception
    ) -> HttpResponse | None:
        """A statement in a schema dropped while the request ran answers as an unknown
        slug, never with public's rows; any other error is left to Django
        (docs/adr/0059)."""
        schema = request_schema(request)
        if schema is None or not lookup.gone_under(exception, schema):
            return None
        served = logs.organization.get()
        log.warning(
            "request_stopped_organization_gone: %s was deleted or purged while the "
            "request ran",
            "" if served is None else served.public_id,
        )
        _known.pop(slug_in(request.path) or "", None)
        request.urlconf = settings.ROOT_URLCONF
        return not_found(request)
