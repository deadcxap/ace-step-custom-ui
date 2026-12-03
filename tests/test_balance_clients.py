import asyncio
import json
from uuid import UUID

import httpx
import pytest

from app.clients.balances import Balances
from app.health import Health, ServiceClient


RUNWARE = "https://api.runware.ai/v1"


async def test_shared_cloud_read_returns_only_balance_and_preserves_service_health():
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def account(request):
        task, = json.loads(request.content)
        assert str(request.url) == RUNWARE and request.method == "POST"
        assert request.headers["Authorization"] == "Bearer test-key"
        assert UUID(task["taskUUID"]).version == 4
        assert task == {"taskUUID": task["taskUUID"], "taskType": "accountManagement", "operation": "getDetails"}
        calls.append(task)
        entered.set()
        await finish.wait()
        return httpx.Response(200, json={"data": [{**task, "team": ["private member"], "apiKeys": ["private key"],
                                                   "organizationName": "private name", "balance": 0.000024}]})

    health = Health()
    async with ServiceClient(health, transport=httpx.MockTransport(account)) as http:
        cache = Balances(http, clock=lambda: 1200, monotonic=lambda: 0)
        first = asyncio.create_task(cache.runware(RUNWARE, "test-key"))
        await entered.wait()
        second = asyncio.create_task(cache.runware(RUNWARE, "test-key"))
        await asyncio.sleep(0)
        assert len(calls) == 1 and all(service.active == 0 for service in health.services.values())
        finish.set()
        answer = {"status": "ok", "remaining_usd": 0.000024, "limit_usd": None, "updated_at": 1200}
        assert await first == await second == answer
        assert await cache.runware(RUNWARE, "test-key") == answer
        assert len(calls) == 1
        assert all(service.last_check is None for service in health.services.values())


@pytest.mark.parametrize("limit,remaining,status", [(5, 0, "ok"), (5, 3.123456, "ok"), (None, None, "unlimited")])
async def test_router_reads_key_allowance_and_retains_it_on_errors(limit, remaining, status):
    now = 100
    reads = []

    def account(request):
        assert str(request.url) == "https://openrouter.ai/api/v1/key" and request.method == "GET"
        assert not request.content and request.headers["Authorization"] == "Bearer account-key"
        reads.append(now)
        if now >= 160:
            return httpx.Response(429, headers={"Retry-After": "30"}, json={"error": "private error"})
        return httpx.Response(200, json={"data": {"limit": limit, "limit_remaining": remaining,
                                                  "label": "private key", "usage": 123.45}})

    health = Health()
    async with ServiceClient(health, transport=httpx.MockTransport(account)) as http:
        cache = Balances(http, clock=lambda: now, monotonic=lambda: now)
        public = {"status": status, "remaining_usd": remaining, "limit_usd": limit, "updated_at": now}
        assert await cache.openrouter("account-key") == public
        now = 159.99
        assert await cache.openrouter("account-key") == public
        now = 160
        stale = {**public, "status": "stale"}
        assert await cache.openrouter("account-key") == stale
        now = 219.99
        assert await cache.openrouter("account-key") == stale
        assert reads == [100, 160]
        assert health.services["openrouter"].last_check is None and health.services["openrouter"].retry_after == 0


async def test_rotation_discards_slow_old_key_and_does_not_expose_a_previous_accounts_allowance():
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def account(request):
        key = request.headers["Authorization"]
        calls.append(key)
        if len(calls) == 1:
            entered.set()
            await finish.wait()
        return httpx.Response(200, json={"data": {"limit": 50, "limit_remaining": len(calls)}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(account)) as http:
        cache = Balances(http)
        old = asyncio.create_task(cache.openrouter("A"))
        await entered.wait()
        assert (await cache.openrouter("B"))["remaining_usd"] == 2
        finish.set()
        assert (await old)["remaining_usd"] is None
        assert (await cache.openrouter("B"))["remaining_usd"] == 2
        assert (await cache.openrouter("A"))["remaining_usd"] == 3
        assert (await cache.openrouter(None))["status"] == "unconfigured"
        assert len(calls) == 3
        assert (await cache.openrouter("A"))["remaining_usd"] == 4


async def test_cancelled_lookup_retries_after_the_cache_window():
    entered = asyncio.Event()
    reads = []
    now = 0

    async def account(request):
        reads.append(now)
        if len(reads) == 1:
            entered.set()
            await asyncio.Event().wait()
        return httpx.Response(200, json={"data": {"limit": 1, "limit_remaining": 0.3}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(account)) as http:
        cache = Balances(http, monotonic=lambda: now)
        first = asyncio.create_task(cache.openrouter("A"))
        await entered.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        assert (await cache.openrouter("A"))["status"] == "unavailable"
        now = 60
        assert (await cache.openrouter("A"))["remaining_usd"] == 0.3
        assert reads == [0, 60]


async def test_cloud_endpoint_change_invalidates_cached_balance_and_ignores_redirect():
    calls = []

    def account(request):
        calls.append(str(request.url))
        if str(request.url) == RUNWARE:
            task, = json.loads(request.content)
            return httpx.Response(200, json={"data": [{**task, "balance": 19}]})
        return httpx.Response(307, headers={"Location": RUNWARE})

    async with httpx.AsyncClient(transport=httpx.MockTransport(account), follow_redirects=True) as http:
        cache = Balances(http)
        other = "https://example.test/alternate"
        assert (await cache.runware(RUNWARE, "A"))["remaining_usd"] == 19
        result = await cache.runware(other, "A")
        assert result == {"status": "unavailable", "remaining_usd": None, "limit_usd": None, "updated_at": None}
        assert await cache.runware(other, "A") == result
        assert calls == [RUNWARE, other]


@pytest.mark.parametrize("provider,body", [
    ("runware", {"data": [{"taskUUID": "wrong", "balance": 500}]}),
    ("openrouter", {"data": {"usage": 18}}),
    ("openrouter", {"data": {"limit": 5, "limit_remaining": True}}),
    ("openrouter", {"data": {"limit": 5, "limit_remaining": None}}),
])
async def test_wrong_envelope_and_absent_allowance_are_unavailable(provider, body):
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    async with httpx.AsyncClient(transport=transport) as http:
        cache = Balances(http)
        result = await cache.runware(RUNWARE, "key") if provider == "runware" else await cache.openrouter("key")
        assert result == {"status": "unavailable", "remaining_usd": None, "limit_usd": None, "updated_at": None}
