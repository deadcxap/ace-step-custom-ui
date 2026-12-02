"""Engine selection and interruption recovery from the administrator's browser."""

import asyncio

import httpx
import pytest

from tests.fakes import FakeServices
from tests.test_studios import make_draft, wait_for_job

pw = pytest.importorskip("playwright.async_api", reason="Install the browser test extra to run Chromium tests")


class InterruptedGenerator(FakeServices):
    def __init__(self):
        super().__init__()
        self.started = asyncio.Event()
        self.disconnect = asyncio.Event()
        self.generations = 0

    def transport(self):
        return httpx.MockTransport(self.serve)

    async def serve(self, request):
        if request.url.host != "yue.invalid":
            return self.handle(request)
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "yue2"}]})
        assert request.url.path == "/v1/tasks/run"
        self.generations += 1
        self.started.set()
        await self.disconnect.wait()
        raise httpx.ReadError("Mock connection lost after submission", request=request)


@pytest.fixture
def upstream():
    return InterruptedGenerator()


async def test_select_cloud_generator_without_credentials(studio):
    await studio.goto("/admin#connections")
    selector = studio.get_by_label("Активный генератор", exact=True)
    await selector.select_option("runware")
    await pw.expect(studio.locator("#runware-config")).to_be_visible()
    await studio.get_by_role("button", name="Сохранить настройки").click()
    await pw.expect(studio.locator("#engine-status")).to_contain_text("RUNWARE_API_KEY")
    await pw.expect(studio.locator("#engine-status")).to_have_attribute("data-health", "red")
    await studio.reload()
    await pw.expect(selector).to_have_value("runware")
    await pw.expect(studio.locator("#engine-status")).to_contain_text("ACE-Step (Runware, облако)")
    for key in ["RUNWARE_API_KEY", "RUNWARE_API_URL", "RUNWARE_MODEL"]:
        response = await studio.request.patch("/api/admin/settings", data={"changes": {key: "override"}})
        assert response.status == 422


async def test_switch_engine_and_resume_another_studios_interrupted_job(studio, upstream):
    panel_url = studio.url
    await studio.goto("/admin#connections")
    selector = studio.get_by_label("Активный генератор", exact=True)
    reset_engine = studio.locator('[data-reset="MUSIC_ENGINE"]')
    license_notice = studio.locator("#yue-license")
    engine = studio.locator("#engine-status")
    save = studio.get_by_role("button", name="Сохранить настройки")
    resume = studio.get_by_role("button", name="Возобновить очередь после проверки YuE2")

    await pw.expect(selector).to_have_value("ace_step")
    await pw.expect(engine).to_contain_text("ACE-Step")
    await pw.expect(license_notice).to_be_hidden()
    await selector.select_option("yue2")
    await pw.expect(license_notice).to_be_visible()
    await pw.expect(license_notice).to_contain_text("CC BY-NC 4.0")
    await pw.expect(engine).to_contain_text("ACE-Step")
    assert (await (await studio.request.get("/api/admin/engine")).json())["name"] == "ace_step"

    await studio.get_by_label("Адрес YuE2", exact=True).fill("http://yue.invalid")
    await save.click()
    await pw.expect(studio.locator("#save-status")).to_have_text("Настройки сохранены")
    await pw.expect(engine).to_contain_text("YuE2 · Доступен", timeout=10000)
    await pw.expect(engine).to_have_attribute("data-health", "green")
    await pw.expect(resume).to_be_hidden()

    credentials = {"username": "artist", "password": "artist-pass"}
    assert (await studio.request.post("/api/admin/users", data=credentials)).status == 201
    async with httpx.AsyncClient(base_url=panel_url, trust_env=False) as artist:
        assert (await artist.post("/login", data=credentials)).status_code == 303
        draft = await make_draft(artist, "Генерация в другой студии")
        response = await artist.post(f"/api/drafts/{draft['id']}/approve",
                                     json={"brief": draft["brief"], "expected_engine": "yue2"})
        response.raise_for_status()
        try:
            await asyncio.wait_for(upstream.started.wait(), 5)
            await pw.expect(selector).to_be_disabled(timeout=10000)
            await pw.expect(reset_engine).to_be_disabled()
            await pw.expect(studio.locator("#engine-busy")).to_contain_text("когда очередь освободится")
            await pw.expect(resume).to_be_hidden()
        finally:
            upstream.disconnect.set()
        await wait_for_job(artist, draft["id"], "uncertain")
        await pw.expect(resume).to_be_visible(timeout=10000)

        await resume.click()
        confirm = studio.get_by_role("dialog", name="Возобновить очередь?")
        await pw.expect(confirm).to_contain_text("Убедитесь, что YuE2 закончил работу")
        await confirm.get_by_role("button", name="Отмена").click()
        await pw.expect(confirm).to_be_hidden()
        await pw.expect(selector).to_be_disabled()
        assert (await (await studio.request.get("/api/admin/engine")).json())["uncertain"]

        await resume.click()
        async with studio.expect_response("**/api/admin/engine/resume") as response:
            await confirm.get_by_role("button", name="Генератор свободен").click()
        assert (await response.value).ok
        await pw.expect(resume).to_be_hidden()
        await pw.expect(selector).to_be_enabled()
        await pw.expect(reset_engine).to_be_enabled()
        await wait_for_job(artist, draft["id"], "failed")
        assert upstream.generations == 1

    await selector.select_option("ace_step")
    await save.click()
    await pw.expect(engine).to_contain_text("ACE-Step")
    await pw.expect(license_notice).to_be_hidden()
