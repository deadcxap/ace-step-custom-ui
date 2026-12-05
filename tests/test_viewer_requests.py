import asyncio
import base64
import gzip
import json
import re
from pathlib import PureWindowsPath

import httpx

from app.main import create_app


BOT = "/api/integrations/streamerbot"
VIEWERS = "/api/viewer-requests"


def event(id="donation-1", text="!ПЕСНЯ   Синтвейв про ночной поезд"):
    return {"event_id": id, "event_type": "donation", "source": "DonationAlerts", "text": text,
            "author": "Alex", "amount": "150,50", "currency": "rub"}


async def test_bot_delivery_is_private_and_deduplicated(studio_settings, upstream):
    app = create_app(studio_settings, transport=upstream.transport())
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://panel.test") as owner,
        httpx.AsyncClient(transport=transport, base_url="http://panel.test") as bot,
        httpx.AsyncClient(transport=transport, base_url="http://panel.test") as other,
    ):
        assert (await bot.get(BOT + "/action")).status_code == 401
        assert (await owner.post("/login", data={"username": "demo", "password": "demo"})).status_code == 303
        (await owner.post("/api/admin/users", json={"username": "artist", "password": "test12345"})).raise_for_status()
        await other.post("/login", data={"username": "artist", "password": "test12345"})
        first_key = (await owner.post(BOT + "/key")).json()["token"]
        second_key = (await other.post(BOT + "/key")).json()["token"]
        headers = {"Authorization": "Bearer " + first_key}
        assert (await bot.post(BOT + "/events", json=event())).status_code == 401
        assert (await bot.post(BOT + "/events", headers=headers, json=event(text="Обычный донат"))).json() == {
            "status": "ignored"}
        assert (await bot.post(BOT + "/events", headers=headers, json=event(text="!песня"))).status_code == 422
        first = await bot.post(BOT + "/events", headers=headers, json=event())
        assert first.status_code == 201
        id = first.json()["id"]
        duplicate = await bot.post(BOT + "/events", headers=headers, json=event())
        assert duplicate.json() == {"id": id, "status": "duplicate"}
        assert upstream.drafts == 0
        other_event = await bot.post(BOT + "/events", headers={"Authorization": "Bearer " + second_key}, json=event())
        assert other_event.status_code == 201 and other_event.json()["id"] != id
        assert (await other.post(f"{VIEWERS}/{id}/accept", json={"revision": 0})).status_code == 404
        snapshot = (await owner.get("/api/state")).json()
        assert snapshot["viewer_requests"]["pending"] == 1
        [item] = snapshot["viewer_requests"]["items"]
        assert (item["request"], item["amount"], item["currency"]) == ("Синтвейв про ночной поезд", "150.50", "RUB")
        command = await owner.patch(f"{VIEWERS}/{id}", json={"revision": 0, "request": "Джаз про ночной поезд"})
        command.raise_for_status()
        assert (await owner.patch(f"{VIEWERS}/{id}", json={"revision": 0, "request": "Устаревшая правка"})).status_code == 409
        draft = (await owner.post(f"{VIEWERS}/{id}/accept", json={"revision": 1})).raise_for_status().json()
        assert draft["request"] == "Джаз про ночной поезд" and upstream.drafts == 1
        assert (await owner.post(f"{VIEWERS}/{id}/accept", json={"revision": 1})).json()["id"] == draft["id"]
        assert (await owner.get("/api/state")).json()["jobs"] == []
        (await owner.post(f"/api/drafts/{draft['id']}/approve", json={"brief": draft["brief"]})).raise_for_status()
        assert (await owner.get("/api/state")).json()["jobs"][0]["id"] == draft["id"]

        assert (await owner.get(BOT)).json()["last_seen"] is not None
        (await owner.delete(BOT + "/key")).raise_for_status()
        assert (await bot.post(BOT + "/events", headers=headers, json=event("new"))).status_code == 401
        download = (await owner.get(BOT + "/action")).raise_for_status()
        content = base64.b64decode(download.content)
        assert content.startswith(b"SBAE")
        subaction = json.loads(gzip.decompress(content[4:]))["data"]["actions"][0]["subActions"][0]
        assert base64.b64decode(subaction["byteCode"]) == (await owner.get("/static/streamerbot-action.cs")).content
        assert first_key.encode() not in base64.b64decode(subaction["byteCode"])
        references = [PureWindowsPath(path) for path in subaction["references"]]
        assert {path.name for path in references if path.is_absolute()} >= {
            "mscorlib.dll", "System.dll", "System.Core.dll"}
        assert PureWindowsPath("Newtonsoft.Json.dll") in references
        assert all(path.name != "System.Net.Http.dll" for path in references)


async def test_double_accept_and_rejection_during_preparation(studio_settings, upstream):
    started = asyncio.Event()
    release = asyncio.Event()

    async def hold(request):
        if request.url.path.endswith("/chat/completions"):
            started.set()
            await release.wait()
        return upstream.handle(request)

    app = create_app(studio_settings, transport=httpx.MockTransport(hold))
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://panel.test",
    ) as client:
        await client.post("/login", data={"username": "demo", "password": "demo"})
        token = (await client.post(BOT + "/key")).json()["token"]
        delivery = await client.post(BOT + "/events", headers={"Authorization": "Bearer " + token}, json=event())
        path = f"{VIEWERS}/{delivery.json()['id']}"
        payload = {"revision": 0}
        async with asyncio.TaskGroup() as group:
            preparing = group.create_task(client.post(path + "/accept", json=payload))
            await asyncio.wait_for(started.wait(), timeout=3)
            try:
                assert (await client.post(path + "/accept", json=payload)).status_code == 409
                assert (await client.post(path + "/reject", json=payload)).status_code == 409
            finally:
                release.set()
        assert preparing.result().status_code == 200 and upstream.drafts == 1
        assert (await client.post(path + "/reject", json=payload)).is_success
        assert (await client.get("/api/state")).json()["drafts"] == []


async def test_viewer_inbox_opens_the_existing_draft_editor(studio):
    from playwright.async_api import expect

    await studio.get_by_role("button", name="Настройки", exact=True).click()
    await studio.get_by_role("button", name="Интеграции", exact=True).click()
    await studio.get_by_role("button", name="Выпустить ключ").click()
    await expect(studio.get_by_label("Новый ключ")).to_have_value(re.compile(r"[A-Za-z0-9_-]{43}"))
    token = await studio.get_by_label("Новый ключ").input_value()
    assert len(token) == 43
    await studio.locator("#integrations-dialog [data-close]").click()
    await studio.locator("#settings-dialog [data-close]").click()
    result = await studio.request.post(BOT + "/events", headers={"Authorization": "Bearer " + token}, data=event())
    assert result.status == 201
    inbox = studio.get_by_role("region", name="Заявки зрителей")
    await expect(inbox.get_by_text("Синтвейв про ночной поезд", exact=True)).to_be_visible(timeout=5000)
    await inbox.get_by_role("button", name="Изменить").click()
    await studio.get_by_label("Описание трека", exact=True).fill("Лоуфай про синий поезд")
    await studio.locator("#viewer-edit").get_by_role("button", name="Сохранить").click()
    await expect(inbox.get_by_text("Лоуфай про синий поезд", exact=True)).to_be_visible()
    await inbox.get_by_role("button", name="Принять").click()
    await expect(studio.locator("#draft-request")).to_have_text("Лоуфай про синий поезд")
