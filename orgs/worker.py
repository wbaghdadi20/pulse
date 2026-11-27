"""The class of every Celery task: it runs in the schema its message names, or not at
all. Why the library's switch alone is not enough: docs/adr/0026-schema-per-tenant.md."""

import logging
from typing import Any, NoReturn

from tenant_schemas_celery.app import get_schema_name_from_task
from tenant_schemas_celery.task import TenantTask

from core import logs

from . import schemas, tenancy
from .errors import NoSuchOrganization
from .tenancy import (
    PUBLIC_SCHEMA,
    current_schema,
    identity_of,
    in_organization,
    logged_as,
)

log = logging.getLogger(__name__)


class OrganizationTask(TenantTask):  # type: ignore[misc]
    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        # Called as a plain function, a task has no message: it runs where it is.
        if self.request.called_directly:
            if not in_organization():
                return super().__call__(*args, **kwargs)
            with logged_as(self._organization_of(current_schema())):
                return super().__call__(*args, **kwargs)
        named = get_schema_name_from_task(self, kwargs) or PUBLIC_SCHEMA
        # The library enters the schema in a signal receiver. When no organization
        # has it, Celery logs the receiver's error and goes on, in public.
        if current_schema() != named:
            self._refuse(named)
        org = None if named == PUBLIC_SCHEMA else self._organization_of(named)
        if self.request.is_eager:  # run in place: its caller's lines come back
            with logged_as(org):
                return super().__call__(*args, **kwargs)
        # Cleared after the task, with the request id (core.logs).
        logs.organization.set(org)
        return super().__call__(*args, **kwargs)

    def _organization_of(self, schema: str) -> logs.ServedOrganization:
        """Read afresh: the library's tenant can be a minute old, or have no slug."""
        # Not at the top: Celery loads this class before Django's models are ready.
        from .models import Organization

        organization_id = schemas.organization_id_of(schema)
        org = (
            None
            if organization_id is None
            else Organization.objects.filter(pk=organization_id)
            .only("public_id", "slug", "schema_name")
            .first()
        )
        if org is None:
            self._refuse(schema)
        return identity_of(org)

    def _refuse(self, schema: str) -> NoReturn:
        problem = f"{self.name} not run: no organization has the schema {schema}"
        log.error(problem)
        raise NoSuchOrganization(problem)

    # Celery's Django task class queues these with Django's on_commit, which would
    # queue from wherever the connection is at commit.
    def delay_on_commit(self, *args: Any, **kwargs: Any) -> None:
        tenancy.on_commit(lambda: self.delay(*args, **kwargs))

    def apply_async_on_commit(self, *args: Any, **kwargs: Any) -> None:
        tenancy.on_commit(lambda: self.apply_async(*args, **kwargs))
