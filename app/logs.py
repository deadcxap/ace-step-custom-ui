"""Startup identification and the panel's Uvicorn access log policy."""

import asyncio
import logging
import os
from importlib import metadata


logger = logging.getLogger("uvicorn.error.panel")


def filter_access_log(record: logging.LogRecord) -> bool:
    # Uvicorn supplies (client, method, path with query, HTTP version, status).
    if not isinstance(record.args, tuple) or len(record.args) != 5:
        return True
    client, method, target, protocol, status = record.args
    if not isinstance(target, str) or not isinstance(status, int):
        return True
    path = target.partition("?")[0]
    record.args = (client, method, path, protocol, status)
    if method == "GET" and path in {"/api/state", "/api/health", "/api/admin/engine"} and (200 <= status < 300 or status == 304):
        return logging.getLogger("uvicorn.access").isEnabledFor(logging.DEBUG)
    return True


def log_startup() -> None:
    logging.getLogger("uvicorn.access").addFilter(filter_access_log)
    version = os.getenv("PANEL_BUILD_VERSION")
    if not version:
        try:
            version = metadata.version("musicgen-custom-ui")
        except metadata.PackageNotFoundError:
            version = "из исходников"
    commit = os.getenv("PANEL_BUILD_COMMIT") or "не указан при сборке"
    logger.info("Запуск панели. Версия %s, коммит %s", version, commit)


def log_task_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and (error := task.exception()) is not None:
        logger.error("Фоновая задача %s остановилась с ошибкой %s", task.get_name(), type(error).__name__)
