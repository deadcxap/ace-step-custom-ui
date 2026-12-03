"""Administrator-only balances in the generator settings and service popover."""

import re
from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest

pw = pytest.importorskip("playwright.async_api")


@pytest.fixture
def studio_settings(studio_settings):
    return replace(studio_settings, runware_key="fake")


@pytest.fixture
async def balances(studio):
    requests = []
    responses = {
        "runware": {"service": "runware", "status": "ok", "remaining_usd": 1.9844, "updated_at": 1660000000,
                    "statistics": {"tracks": 7, "cost_per_minute_usd": 0.0075}, "estimated_minutes": 264.59},
        "openrouter": {"service": "openrouter", "status": "ok", "remaining_usd": 3.65, "limit_usd": 10,
                       "updated_at": 1660000000},
    }

    async def serve(route):
        service, = parse_qs(urlsplit(route.request.url).query)["service"]
        requests.append(service)
        await route.fulfill(json=responses[service])

    await studio.route("**/api/admin/balances?*", serve)
    return requests, responses


async def test_settings_preview_balance_before_saving_and_refresh_after_key_change(studio, balances):
    requests, data = balances
    await studio.goto("/admin")
    await pw.expect(studio.locator("#global-fields")).to_be_enabled()
    assert not requests
    await studio.get_by_role("tab", name="Подключения").click()
    router = studio.locator("#openrouter-balance")
    cloud = studio.locator("#runware-balance")
    await pw.expect(router).to_contain_text("3,65 $ из 10,00 $")
    await pw.expect(cloud).to_be_hidden()
    selector = studio.get_by_label("Активный генератор", exact=True)
    await selector.select_option("runware")
    await pw.expect(cloud).to_contain_text("1,9844 $")
    cloud_key = studio.get_by_label("Ключ API Runware", exact=True)
    await pw.expect(cloud_key).to_have_value("")
    await pw.expect(cloud_key).to_have_attribute("placeholder", "Внешнее значение")
    await pw.expect(cloud).to_contain_text("Средняя цена минуты · 0,0075 $ по 7 трекам")
    await pw.expect(cloud).to_contain_text("Хватит примерно на 264 мин")
    await pw.expect(studio.locator("#engine-status")).to_contain_text("ACE-Step")
    assert (await (await studio.request.get("/api/admin/engine")).json())["name"] == "ace_step"
    await selector.select_option("yue2")
    await pw.expect(cloud).to_be_hidden()
    await selector.select_option("runware")
    await pw.expect(cloud).to_be_visible()
    assert requests == ["openrouter", "runware"]

    data["runware"]["remaining_usd"] = 1.75
    data["openrouter"].update(status="unlimited", remaining_usd=None, limit_usd=None)
    await studio.get_by_label("Адрес API Runware", exact=True).fill("https://api.runware.ai/alternate")
    await studio.get_by_label("Ключ API OpenRouter", exact=True).fill("new-fake")
    await studio.get_by_role("button", name="Сохранить настройки").click()
    await pw.expect(router).to_contain_text("Лимит ключа OpenRouter не установлен")
    await pw.expect(cloud).to_contain_text("1,75 $")
    assert requests.count("runware") == 2
    assert requests.count("openrouter") == 2


async def test_popover_reads_only_visible_services_and_keeps_health_independent(studio, balances):
    requests, data = balances
    data["runware"].update(status="stale", remaining_usd=0.0045, estimated_minutes=0.6)
    data["openrouter"].update(status="unavailable", remaining_usd=None, updated_at=None)
    trigger = studio.locator("#connection")
    popover = studio.locator("#health-popover")
    await trigger.click()
    await pw.expect(popover).to_contain_text("Остаток лимита ключа OpenRouter · данные недоступны")
    assert requests == ["openrouter"]
    await studio.keyboard.press("Escape")
    response = await studio.request.patch("/api/admin/settings", data={"changes": {"MUSIC_ENGINE": "runware"}})
    assert response.ok
    await pw.expect(studio.locator("#active-engine")).to_contain_text("Runware")
    assert requests == ["openrouter"]
    await trigger.click()
    cloud = popover.locator('[data-balance="runware"]')
    await pw.expect(cloud).to_contain_text("0,0045 $")
    await pw.expect(cloud).to_contain_text("Хватит меньше чем на минуту")
    await pw.expect(cloud).to_contain_text("Не удалось обновить · данные на")
    await pw.expect(cloud.locator("xpath=ancestor::li")).to_have_attribute("data-health", "green")
    await studio.keyboard.press("Escape")
    await trigger.click()
    await pw.expect(cloud).to_be_visible()
    assert requests == ["openrouter", "runware"]

    # A track from another studio updates the open administrator forecast inside the one-minute window.
    async def completed_cloud_track(route):
        response = await route.fetch()
        state = await response.json()
        state["history"].append({"id": "cloud-track", "request": "Чужая музыка", "created_at": 1660000000,
                                 "engine": "runware", "status": "ready", "is_own": False})
        await route.fulfill(json=state)

    data["runware"].update(status="ok", estimated_minutes=4)
    await studio.route("**/api/state", completed_cloud_track)
    await pw.expect(cloud).to_contain_text("Хватит примерно на 4 мин", timeout=10000)
    assert requests == ["openrouter", "runware", "runware"]


async def test_studio_members_have_no_balance_requests_or_estimates(studio, balances):
    requests, _ = balances
    credentials = {"username": "artist", "password": "artist-pass"}
    assert (await studio.request.post("/api/admin/users", data=credentials)).status == 201
    assert (await studio.request.patch("/api/admin/settings", data={"changes": {"MUSIC_ENGINE": "runware"}})).ok
    await studio.request.post("/logout")
    await studio.request.post("/login", form=credentials)
    await studio.goto("/")
    await pw.expect(studio.locator("#active-engine")).to_contain_text("Runware")
    await studio.locator("#connection").click()
    await pw.expect(studio.locator("#health-services")).to_contain_text("OpenRouter")
    await pw.expect(studio.locator("#health-popover [data-balance]")).to_have_count(0)
    assert requests == []


async def test_upgraded_admin_sees_balances_with_old_bundles_still_cached(studio, balances):
    requests, _ = balances
    change = await studio.request.patch("/api/admin/settings", data={"changes": {"MUSIC_ENGINE": "runware"}})
    assert change.ok

    # A browser or proxy can still serve pre-balance JavaScript at either old URL.
    async def cached_bundle(route):
        await route.fulfill(content_type="application/javascript", body="/* Cached pre-balance UI */")

    await studio.route(re.compile(r"/static/(?:admin|panel)\.js$"), cached_bundle)
    await studio.goto("/admin#connections")
    await pw.expect(studio.locator("#runware-balance")).to_contain_text("Хватит примерно на 264 мин")
    await pw.expect(studio.locator("#openrouter-balance")).to_contain_text("3,65 $ из 10,00 $")

    await studio.goto("/")
    await studio.locator("#connection").click()
    popover = studio.locator("#health-popover")
    await pw.expect(popover.locator('[data-balance="runware"]')).to_contain_text("Хватит примерно на 264 мин")
    await pw.expect(popover.locator('[data-balance="openrouter"]')).to_contain_text("3,65 $ из 10,00 $")
    assert sorted(requests) == ["openrouter", "openrouter", "runware", "runware"]
