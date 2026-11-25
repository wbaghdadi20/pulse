"""The class of every Celery task: it runs in the schema its message names, or not at
all. Why the library's switch alone is not enough: docs/adr/0026-schema-per-tenant.md."""

import logging
from typing import Any

from tenant_schemas_celery.app import get_schema_name_from_task
from tenant_schemas_celery.task import TenantTask

from . import tenancy
from .errors import NoSuchOrganization
from .tenancy import PUBLIC_SCHEMA, current_schema

log = logging.getLogger(__name__)


class OrganizationTask(TenantTask):  # type: ignore[misc]
    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        # Called as a plain function, a task has no message: it runs where it is.
        if not self.request.called_directly:
            named = get_schema_name_from_task(self, kwargs) or PUBLIC_SCHEMA
            # The library enters the schema in a signal receiver. When no
            # organization has it, Celery logs the receiver's error and goes on,
            # with the connection in public.
            if current_schema() != named:
                problem = f"{self.name} not run: no organization has the schema {named}"
                log.error(problem)
                raise NoSuchOrganization(problem)
        return super().__call__(*args, **kwargs)

    # Celery's Django task class queues these with Django's on_commit, which would
    # queue from wherever the connection is at commit.
    def delay_on_commit(self, *args: Any, **kwargs: Any) -> None:
        tenancy.on_commit(lambda: self.delay(*args, **kwargs))

    def apply_async_on_commit(self, *args: Any, **kwargs: Any) -> None:
        tenancy.on_commit(lambda: self.apply_async(*args, **kwargs))
