import asyncio
import logging
from collections import Counter
from datetime import datetime, timezone
from email.utils import format_datetime

import httpx
import pytest
from fastapi.testclient import TestClient

from app.clients.openrouter import BASE_URL
from app.config import Settings
from app.health import Health, ServiceClient, check_endpoint
from app.main import create_app
from tests.fakes import FakeServices


async def finish_checks(health):
    await asyncio.gather(*(row.probe for row in health.services.values() if row.probe))


def test_only_failures_at_thresholds_and_recovery_are_logged(caplog, monkeypatch):
    log = logging.getLogger("uvicorn.error.panel.health")
    monkeypatch.setattr(log, "handlers", [caplog.handler])
    monkeypatch.setattr(log, "propagate", False)
    caplog.set_level(logging.INFO, logger=log.name)
    health = Health()
    health.observe("ace")
    health.observe("openrouter")
    for _ in range(10):
        health.observe("ace", "private upstream detail", http_status=503)
    for _ in range(10):
        health.observe("ace")

    assert caplog.messages == [
        "Первая неудачная проверка связи с ACE-Step (HTTP 503).",
        "ACE-Step недоступен после 4 неудачных проверок подряд (HTTP 503).",
        "Связь с ACE-Step восстановлена. Ошибок подряд было 10.",
    ]
    assert [r.levelname for r in caplog.records] == ["WARNING", "ERROR", "INFO"]


async def test_shared_probes_thresholds_and_passive_recovery():
    now = 1000
    health = Health(clock=lambda: now, monotonic=lambda: now)
    requests = Counter()
    available = True

    def handle(req):
        path = req.url.path
        assert req.headers["Authorization"] == "Bearer dummy"
        requests[path] += 1
        if path == "/v1/stats":
            if not available:
                raise httpx.ConnectError("private-upstream-address", request=req)
            return httpx.Response(200, json={"data": {"queue_size": 0}})
        if path == "/api/v1/key":
            return httpx.Response(200, json={"data": {"label": "secret-token-metadata"}})
        assert path == "/query_result"
        return httpx.Response(200, json={})

    async with ServiceClient(health, transport=httpx.MockTransport(handle)) as http:
        health.probes = {
            "ace": lambda: check_endpoint(http, "http://ace.test/v1/stats", "dummy", "ace"),
            "openrouter": lambda: check_endpoint(http, BASE_URL + "/key", "dummy", "openrouter"),
        }
        for _ in range(30):
            assert health.snapshot()["status"] == "yellow"
        await finish_checks(health)
        first = health.snapshot()
        assert first["status"] == "green" and "secret-token-metadata" not in str(first)
        assert requests == {"/v1/stats": 1, "/api/v1/key": 1}
        available = False
        for failure in range(1, 9):
            now += 14
            health.snapshot()
            await finish_checks(health)
            assert requests["/v1/stats"] == failure
            now += 1
            health.snapshot()
            await finish_checks(health)
            current = health.snapshot()
            ace = current["services"]["ace"]
            assert current["status"] == ace["status"] == ("red" if failure >= 4 else "yellow")
            assert ace["failures"] == failure and ace["last_success"] == 1000
            assert ace["last_check"] == now and "private-upstream-address" not in ace["detail"]
        assert requests == {"/v1/stats": 9, "/api/v1/key": 3}
        await http.post("http://ace.test/query_result", headers={"Authorization": "Bearer dummy"})
        assert health.snapshot()["status"] == "green"
        assert health.snapshot()["services"]["ace"]["failures"] == 0
        # Ordinary work keeps the service fresh even without explicit probes.
        for _ in range(20):
            now += 2.5
            await http.post("http://ace.test/query_result", headers={"Authorization": "Bearer dummy"})
            health.snapshot()
            await finish_checks(health)
        assert requests["/v1/stats"] == 9
        await health.close()


@pytest.mark.parametrize("delay", ["360", format_datetime(datetime.fromtimestamp(1360, timezone.utc), usegmt=True)])
async def test_rate_limit_and_late_probe_do_not_override_newer_work(delay):
    now = 1000
    health = Health(clock=lambda: now, monotonic=lambda: now)
    started = asyncio.Event()
    release = asyncio.Event()
    requests = Counter()

    async def handle(req):
        path = req.url.path
        requests[path] += 1
        if path == "/api/v1/key":
            started.set()
            await release.wait()
            return httpx.Response(429, headers={"Retry-After": delay})
        return httpx.Response(200, json={"data": {"queue_size": 0, "label": "ok"}})

    async with ServiceClient(health, transport=httpx.MockTransport(handle)) as http:
        health.probes = {
            "ace": lambda: check_endpoint(http, "http://ace.test/v1/stats", "dummy", "ace"),
            "openrouter": lambda: check_endpoint(http, BASE_URL + "/key", "dummy", "openrouter"),
        }
        health.snapshot()
        await started.wait()
        for _ in range(10):
            health.snapshot()
        await http.post(BASE_URL + "/chat/completions")
        release.set()
        await finish_checks(health)
        assert health.snapshot()["services"]["openrouter"]["status"] == "green"
        now += 350
        health.snapshot()
        await finish_checks(health)
        assert requests["/api/v1/key"] == 1
        now += 10
        health.snapshot()
        await finish_checks(health)
        assert requests["/api/v1/key"] == 2
        assert health.snapshot()["services"]["openrouter"]["failures"] == 1
        await health.close()


async def test_drafting_does_not_trigger_parallel_health_requests_or_report_bad_input_as_outage():
    health = Health()
    started = asyncio.Event()
    release = asyncio.Event()
    key_checks = 0

    async def handle(req):
        nonlocal key_checks
        if req.url.path == "/api/v1/key":
            key_checks += 1
            return httpx.Response(200, json={"data": {"label": "ok"}})
        started.set()
        await release.wait()
        return httpx.Response(422)

    async with ServiceClient(health, transport=httpx.MockTransport(handle)) as http:
        health.observe("ace")
        health.probes = {"openrouter": lambda: check_endpoint(http, BASE_URL + "/key", "dummy", "openrouter")}
        drafting = asyncio.create_task(http.post(BASE_URL + "/chat/completions"))
        await started.wait()
        health.snapshot()
        assert health.services["openrouter"].probe is None
        release.set()
        await drafting
        assert health.services["openrouter"].failures == 0
        health.snapshot()
        await finish_checks(health)
        assert key_checks == 1 and health.snapshot()["status"] == "green"
        await health.close()


def test_health_is_authenticated_and_never_submits_a_job(tmp_path):
    upstream = FakeServices()
    config = Settings(tmp_path, "http://ace.test", "fake", "fake", "test/model", "demo", "demo")
    with TestClient(create_app(config, transport=upstream.transport())) as client:
        assert client.get("/api/health").status_code == 401
        assert client.post("/login", data={"username": "demo", "password": "demo"},
                           follow_redirects=False).status_code == 303
        initial = client.get("/api/health").json()
        assert set(initial["services"]) == {"app", "ace", "openrouter"}
        report = client.get("/api/state").json()["health"]
        assert report["status"] == "green"
        assert upstream.drafts == 0 and upstream.submissions == []
