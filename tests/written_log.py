"""What the processes really write: the handler of core.logs.logging_config, filters
and format included, writing to memory instead of stdout."""

import json
import logging
import logging.config
from io import StringIO
from typing import Any

from core.logs import logging_config


class Written:
    def __init__(self, level: str) -> None:
        self.stream = StringIO()
        config = logging_config(level)
        config["handlers"]["stdout"]["stream"] = self.stream
        configured = logging.config.DictConfigurator(config)
        configured.config["formatters"] = {
            name: configured.configure_formatter(formatter)
            for name, formatter in config["formatters"].items()
        }
        configured.config["filters"] = {
            name: configured.configure_filter(each)
            for name, each in config["filters"].items()
        }
        self.handler = configured.configure_handler(config["handlers"]["stdout"])

    def lines(self) -> list[dict[str, Any]]:
        return [json.loads(line) for line in self.stream.getvalue().splitlines()]

    def messages(self) -> list[str]:
        return [line["message"] for line in self.lines()]
