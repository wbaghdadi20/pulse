import json
import logging
from collections.abc import Callable
from typing import Any

import pytest

from core.logs import ContextFilter
from tests.core.test_logs import json_formatter


@pytest.fixture
def logged(caplog) -> Callable[[], list[dict[str, Any]]]:
    """Call it after the requests: every record so far, as the real handler would
    write it. The filter added here is the one that handler has."""
    caplog.set_level(logging.INFO)
    caplog.handler.addFilter(ContextFilter())
    formatter = json_formatter()
    return lambda: [json.loads(formatter.format(record)) for record in caplog.records]
