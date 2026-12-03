import asyncio

import httpx

from app.config import Settings
from app.main import create_app


BALANCES = "/api/admin/balances"


async def test_key_quota_uses_current_credentials_and_requires_an_admin(tmp_path):
    seen = []
    started, finish = asyncio.Event(), asyncio.Event()

    async def upstream(request):
        assert request.method == "GET" and str(request.url) == "https://openrouter.ai/api/v1/key"
        credential = request.headers["Authorization"]
        seen.append(credential)
        if credential == "Bearer external-key":
            started.set()
            await finish.wait()
        return httpx.Response(200, json={"data": {"limit": 5, "limit_remaining": 3.125, "label": "private label"}})

    config = Settings(tmp_path, "", "", "external-key", "", "admin", "local-admin")
    app = create_app(config, transport=httpx.MockTransport(upstream))
    server = httpx.ASGITransport(app=app)
    endpoint = BALANCES + "?service=openrouter"
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=server, base_url="http://panel.test") as admin,
                httpx.AsyncClient(transport=server, base_url="http://panel.test") as member):
        for service in ("openrouter", "runware"):
            assert (await member.get(BALANCES, params={"service": service})).status_code == 401
        assert (await admin.post("/login", data={"username": "admin", "password": "local-admin"})).status_code == 303
        credentials = {"username": "studio", "password": "studio-password"}
        (await admin.post("/api/admin/users", json=credentials)).raise_for_status()
        assert (await member.post("/login", data=credentials)).status_code == 303
        for service in ("openrouter", "runware"):
            assert (await member.get(BALANCES, params={"service": service})).status_code == 403
        cloud = (await admin.get(BALANCES, params={"service": "runware"})).raise_for_status().json()
        assert cloud["status"] == "unconfigured" and cloud["estimated_minutes"] is None
        assert cloud["statistics"]["tracks"] == 0 and not seen

        pending = asyncio.create_task(admin.get(endpoint))
        try:
            await asyncio.wait_for(started.wait(), timeout=3)
            (await admin.patch("/api/admin/settings", json={"changes": {"OPENROUTER_API_KEY": "saved-key"}})).raise_for_status()
        finally:
            finish.set()
        assert (await pending).status_code == 409
        response = (await admin.get(endpoint)).raise_for_status()
        details = response.json()
        assert details["status"] == "ok" and details["remaining_usd"] == 3.125 and details["limit_usd"] == 5
        assert response.headers["cache-control"] == "private, no-store"
        assert "private label" not in response.text and "saved-key" not in response.text
        assert (await admin.get(endpoint)).json() == details
        assert seen == ["Bearer external-key", "Bearer saved-key"]
