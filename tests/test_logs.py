import logging

import pytest

from app.logs import filter_access_log, log_startup


@pytest.mark.parametrize(("method", "path", "status", "level", "visible"), [
    ("GET", "/api/state", 200, logging.INFO, False),
    ("GET", "/api/health", 304, logging.INFO, False),
    ("GET", "/api/state", 200, logging.DEBUG, True),
    ("GET", "/api/state", 401, logging.INFO, True),
    ("GET", "/api/health", 503, logging.INFO, True),
    ("POST", "/api/drafts", 201, logging.INFO, True),
])
def test_poll_access_logs(method, path, status, level, visible, caplog):
    access = logging.getLogger("uvicorn.access")
    record = access.makeRecord(access.name, logging.INFO, __file__, 1, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1", method, path + "?private=value", "1.1", status), None)
    with caplog.at_level(level, logger=access.name):
        assert filter_access_log(record) is visible
    assert record.getMessage() == f'127.0.0.1 - "{method} {path} HTTP/1.1" {status}'


def test_startup_identifies_published_build(monkeypatch, caplog):
    monkeypatch.setenv("PANEL_BUILD_VERSION", "v1.2.3")
    monkeypatch.setenv("PANEL_BUILD_COMMIT", "e0" * 20)
    logger = logging.getLogger("uvicorn.error.panel")
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setattr(logger, "propagate", False)
    with caplog.at_level(logging.INFO, logger=logger.name):
        log_startup()
    assert caplog.messages == ["Запуск панели. Версия v1.2.3, коммит " + "e0" * 20]
