"""YuE2 studio controls, backed by the local panel and an offline audio server."""

import asyncio
import base64
import io
import json
import wave

import httpx
import pytest

from tests.fakes import FakeServices

pw = pytest.importorskip("playwright.async_api")

ABC = """M:6/8
L:1/16
Q:1/4=90
K:C
% intro
[V:Vocal] z12 | z12 |
[V:Ins] C12 | C12 |
% verse
[V:Vocal] A12 | A12 |
[V:Ins] C12 | C12 |
"""


class YueServices(FakeServices):
    def __init__(self):
        super().__init__()
        self.yue_requests = []
        self.finish_track = asyncio.Event()
        self.online = True
        self.score = ABC

    def transport(self):
        return httpx.MockTransport(self.handle_yue)

    async def handle_yue(self, request):
        if request.url.host != "yue.invalid":
            return self.handle(request)
        if request.url.path == "/health":
            if not self.online:
                return httpx.Response(503)
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "yue2"}]})
        assert request.url.path == "/v1/tasks/run"
        task = json.loads(request.content)["request"]
        self.yue_requests.append(task)
        abc = task["options"].get("abc", self.score)
        result = {"artifacts": [{"id": "score", "kind": "custom", "payload": base64.b64encode(abc.encode()).decode()}]}
        if "stop_after" not in task["options"]:
            await self.finish_track.wait()
            audio = io.BytesIO()
            with wave.open(audio, "wb") as writer:
                writer.setparams((2, 2, 48000, 0, "NONE", "NONE"))
                writer.writeframes(bytes(48000 * 4))
            result["audio"] = base64.b64encode(audio.getvalue()).decode()
        return httpx.Response(200, json=result)


@pytest.fixture
def upstream():
    return YueServices()


async def change_engine(page, engine):
    result = await page.request.patch("/api/admin/settings", data={"changes": {
        "MUSIC_ENGINE": engine, "YUE_API_URL": "http://yue.invalid",
    }})
    assert result.ok, await result.text()


@pytest.mark.parametrize(("original", "outside"), [(24, 25), (320, 319)])
async def test_keep_native_tempo_outside_manual_range(studio, upstream, original, outside):
    upstream.score = ABC.replace("1/4=90", f"1/4={original}")
    upstream.finish_track.set()
    await change_engine(studio, "yue2")
    await studio.reload()
    await studio.locator("#request").fill("Песня в исходном темпе")
    await studio.locator("#create-draft").click()
    await studio.locator("#prepare-score").click()
    tempo = studio.locator("#score-tempo")
    approve = studio.locator("#approve-draft")
    await pw.expect(tempo).to_have_value(str(original))
    await pw.expect(studio.locator("#score-tempo-hint")).to_contain_text(f"исходный темп {original} BPM")
    await pw.expect(approve).to_be_enabled()
    await tempo.fill(str(outside))
    await pw.expect(approve).to_be_disabled()
    assert not await tempo.evaluate("field => field.checkValidity()")
    draft = (await (await studio.request.get("/api/state")).json())["drafts"][0]
    invalid = await studio.request.post(f"/api/drafts/{draft['id']}/approve", data={
        "brief": draft["brief"], "expected_engine": "yue2", "score": {"id": draft["score"]["id"], "tempo": outside},
    })
    assert invalid.status == 400
    await tempo.fill("120")
    await pw.expect(approve).to_be_enabled()
    await tempo.fill(str(original))
    async with studio.expect_response("**/approve") as approval:
        await approve.click()
    assert (await approval.value).ok
    await pw.expect(studio.locator(".history-row .history-download")).to_be_visible(timeout=10000)
    assert upstream.yue_requests[-1]["options"]["abc"] == upstream.score


async def test_score_preview_edits_private_draft_and_publishes_playable_track(studio, upstream):
    page = studio
    upstream.score = ABC.replace("% verse", "[V:Vocal] z12 | z12 | z12 |\n[V:Ins] C12 | C12 | C12 |\n% verse")
    await change_engine(page, "yue2")
    await page.reload()
    await pw.expect(page.locator("#active-engine")).to_contain_text("YuE2")
    await page.locator("#connection").click()
    await pw.expect(page.locator("#health-services")).to_contain_text("YuE2")
    await page.keyboard.press("Escape")
    await page.locator("#request").fill("Кошачий вальс")
    await page.locator("#create-draft").click()
    prepare = page.get_by_role("button", name="1. Генерация партитуры", exact=True)
    render = page.get_by_role("button", name="2. Генерация трека", exact=True)
    await pw.expect(prepare).to_be_enabled()
    await pw.expect(render).to_be_enabled()
    await pw.expect(page.locator("#yue-mode")).to_have_count(0)
    await pw.expect(page.locator("#open-reference")).to_be_hidden()
    await pw.expect(page.locator("#score-preview")).to_be_hidden()
    for width in (960, 360):
        await page.set_viewport_size({"width": width, "height": 800})
        first, second = await asyncio.gather(prepare.bounding_box(), render.bounding_box())
        assert first["x"] + first["width"] <= second["x"] + 1
        assert max(first["y"], second["y"]) < min(first["y"] + first["height"], second["y"] + second["height"])
        assert second["x"] + second["width"] <= width
    await prepare.click()
    await pw.expect(page.locator("#score-preview")).to_be_visible()
    await pw.expect(page.locator("#score-tempo")).to_be_focused()
    await pw.expect(render).to_be_enabled()
    await pw.expect(page.locator("#score-estimate")).to_contain_text("Тактов 7 · Расчётная длительность 0:14")
    meter = page.get_by_role("combobox", name="Музыкальный размер", exact=True)
    await pw.expect(meter).to_have_value("6/8")
    await pw.expect(meter.locator("option")).to_have_text(["2/4", "3/4", "4/4", "6/8"])
    intro = page.locator("#score-intro-summary")
    trim = page.locator("#score-trim")
    await pw.expect(intro).to_have_text("Вступление — 5 тактов (0:10)")
    await pw.expect(trim.locator("option")).to_have_text(["Оставить целиком", "2 такта", "5 тактов"])
    await trim.select_option("1")
    await pw.expect(intro).to_have_text("Вступление — 5 тактов. Останется 3 такта (0:06)")
    await meter.select_option("4/4")
    await pw.expect(intro).to_have_text("Вступление — 5 тактов. Останется 3 такта (0:08)")
    await pw.expect(page.locator("#score-estimate")).to_contain_text("0:13")
    await page.locator("#score-tempo").fill("120")
    await trim.select_option("2")
    await pw.expect(intro).to_have_text("Вступление — 5 тактов. Останется 0 тактов (0:00)")
    await pw.expect(page.locator("#score-estimate")).to_contain_text("0:04")
    await page.reload()
    await pw.expect(page.locator("#score-tempo")).to_have_value("120")
    await pw.expect(meter).to_have_value("4/4")
    await pw.expect(trim).to_have_value("2")

    await page.locator("#brief-style").fill("slow jazz")
    await pw.expect(page.locator("#score-preview")).to_be_hidden()
    await pw.expect(render).to_be_enabled()
    await page.locator("#prepare-score").click()
    await pw.expect(page.locator("#score-tempo")).to_have_value("90")
    await pw.expect(meter).to_have_value("6/8")
    await meter.select_option("2/4")
    await page.locator("#score-tempo").fill("120")
    await trim.select_option("2")
    lyrics = await page.locator("#brief-lyrics").input_value()
    try:
        async with page.expect_request("**/approve") as approval:
            await page.locator("#approve-draft").click()
        payload = (await approval.value).post_data_json
        assert payload["expected_engine"] == "yue2"
        assert payload["score"]["tempo"] == 120 and payload["score"]["trim_intro_blocks"] == 2
        assert payload["score"]["meter"] == "2/4"
        await pw.expect(page.locator("#jobs")).to_contain_text("Прошло", timeout=10000)
        await pw.expect(page.locator("#jobs progress")).to_have_count(0)
        await page.locator(".history-details > summary").click()
        history = page.locator(".history-content")
        await pw.expect(history).to_contain_text("Текст для YuE2")
        brief = history.locator(".history-brief")
        await pw.expect(brief).to_contain_text("По подготовленной партитуре")
        await pw.expect(brief.get_by_text("Темп черновика", exact=True).locator("+ dd")).to_have_text("115 BPM")
        details = history.locator(".history-score-params")
        for label, value in (("Темп партитуры", "120 BPM"), ("Размер партитуры", "2/4"), ("Тактов в треке", "2"),
                             ("Расчётная длительность", "0:02"), ("Тактов вступления", "0"),
                             ("Убрано тактов вступления", "5"), ("Убрано блоков вступления", "2")):
            await pw.expect(details.get_by_text(label, exact=True).locator("+ dd")).to_have_text(value)
        await pw.expect(history.locator(".history-engine-params")).to_contain_text("guidance_scale")
        await history.locator(".generation-payload > summary").click()
        sent = json.loads(await history.locator(".generation-payload pre").inner_text())
        assert sent == {"model": "yue2", "request": upstream.yue_requests[-1]}
    finally:
        upstream.finish_track.set()
    link = page.get_by_role("link", name="Скачать партитуру ABC")
    await pw.expect(link).to_be_visible(timeout=10000)
    await pw.expect(history.locator(".generation-payload pre")).to_be_visible()
    score = await page.request.get(await link.get_attribute("href"))
    abc = await score.text()
    assert score.ok and "Q:1/4=120" in abc and "M:2/4" in abc
    audio = await page.request.get(await page.locator(".history-download").get_attribute("href"), headers={"Range": "bytes=0-3"})
    assert audio.status == 206 and await audio.body() == b"fLaC"
    await page.get_by_role("button", name="Слушать").click()
    await pw.expect(page.locator("#player-lyrics-content")).to_contain_text("Кот проспал")
    assert [r["options"].get("stop_after") for r in upstream.yue_requests] == ["abc", "abc", None]
    assert upstream.yue_requests[-1]["lyrics"] == lyrics


async def test_score_without_intro_hides_trim_and_can_render(studio, upstream):
    verse = ABC[:ABC.index("% intro")] + ABC[ABC.index("% verse"):]
    upstream.score = verse.replace("6/8", "7/8").replace("A12", "A8-A6").replace("C12", "C8-C6")
    upstream.finish_track.set()
    await change_engine(studio, "yue2")
    await studio.reload()
    await studio.locator("#request").fill("Песня с первого такта")
    await studio.locator("#create-draft").click()
    await studio.locator("#prepare-score").click()
    await pw.expect(studio.locator("#score-preview")).to_be_visible()
    await pw.expect(studio.locator("#score-trim")).to_be_hidden()
    await pw.expect(studio.locator("#score-intro-summary")).to_have_text("Вступления нет")
    await pw.expect(studio.locator("#score-estimate")).to_contain_text("0:05")
    meter = studio.get_by_role("combobox", name="Музыкальный размер", exact=True)
    await pw.expect(meter).to_have_value("7/8")
    await meter.select_option("3/4")
    await pw.expect(studio.locator("#score-estimate")).to_contain_text("0:04")
    # Older saved edits only include tempo and intro trimming.
    await studio.evaluate("""() => {
        const key = Object.keys(sessionStorage).find(key => key.includes(".score."));
        const edit = JSON.parse(sessionStorage.getItem(key));
        delete edit.meter;
        sessionStorage.setItem(key, JSON.stringify(edit));
    }""")
    await studio.reload()
    await pw.expect(meter).to_have_value("7/8")
    async with studio.expect_request("**/approve") as approval:
        await studio.locator("#approve-draft").click()
    assert (await approval.value).post_data_json["score"]["trim_intro_blocks"] == 0
    await pw.expect(studio.locator(".history-listen")).to_be_visible(timeout=10000)
    assert upstream.yue_requests[-1]["options"]["abc"] == upstream.score


async def test_engine_switch_preserves_incompatible_ace_draft_fields(studio, upstream):
    page = studio
    upstream.instrumental = True
    await page.locator("#request").fill("Инструментал")
    await page.locator("#create-draft").click()
    await page.locator("#brief-duration").fill("150")
    await page.locator("#brief-time").select_option("6")
    await pw.expect(page.locator("#save-status")).to_have_text("Сохранено")
    await change_engine(page, "yue2")
    await pw.expect(page.locator("#generation-blocker")).to_contain_text("снимите отметку")
    await pw.expect(page.locator("#approve-draft")).to_be_disabled()
    await pw.expect(page.locator("#brief-duration")).to_be_hidden()
    await pw.expect(page.locator("#brief-time")).to_be_hidden()
    await change_engine(page, "ace_step")
    await pw.expect(page.locator("#active-engine")).to_contain_text("ACE-Step")
    await pw.expect(page.locator("#brief-duration")).to_be_visible()
    await pw.expect(page.locator("#brief-duration")).to_have_value("150")
    await pw.expect(page.locator("#brief-time")).to_have_value("6")
    await pw.expect(page.locator("#brief-instrumental")).to_be_checked()
    await pw.expect(page.locator("#approve-draft")).to_be_enabled()
    assert not upstream.yue_requests and not upstream.submissions

    await change_engine(page, "yue2")
    await pw.expect(page.locator("#generation-blocker")).to_be_visible()
    await page.locator("#brief-instrumental").uncheck()
    await page.locator("#brief-lyrics").fill("[Verse]\nУтро над рекой")
    try:
        async with page.expect_request("**/approve") as approval:
            await page.locator("#approve-draft").click()
        sent = (await approval.value).post_data_json
        assert sent["expected_engine"] == "yue2" and "score" not in sent
        assert sent["brief"]["duration"] == 150
        await page.locator(".history-details > summary").click()
        history = page.locator(".history-content")
        await pw.expect(history.locator(".history-brief")).to_contain_text("Прямая генерация")
        await pw.expect(history.locator(".history-score-params")).to_have_count(0)
    finally:
        upstream.finish_track.set()
    await pw.expect(page.locator(".history-listen")).to_be_visible(timeout=10000)
    task, = upstream.yue_requests
    assert "abc" not in task["options"] and "stop_after" not in task["options"]
    # A one-shot job first learns its actual score when the server returns the audio.
    actual = history.locator(".history-score-params")
    for label, value in (("Темп партитуры", "90 BPM"), ("Размер партитуры", "6/8"), ("Тактов в треке", "4"),
                         ("Расчётная длительность", "0:08"), ("Тактов вступления", "2")):
        await pw.expect(actual.get_by_text(label, exact=True).locator("+ dd")).to_have_text(value)
    await history.locator(".generation-payload > summary").click()
    assert json.loads(await history.locator(".generation-payload pre").inner_text()) == {"model": "yue2", "request": task}


async def test_offline_generator_keeps_lyrics_editable_and_blocks_planning_and_approval(studio, upstream):
    page = studio
    upstream.online = False
    await change_engine(page, "yue2")
    await page.reload()
    await page.locator("#request").fill("Песня пока генератор выключен")
    await page.locator("#create-draft").click()
    await pw.expect(page.locator("#generation-blocker")).to_contain_text("YuE2")
    await pw.expect(page.locator("#approve-draft")).to_be_disabled()
    await page.locator("#brief-lyrics").fill("Пишем слова и сохраняем")
    await pw.expect(page.locator("#save-status")).to_have_text("Сохранено")
    await pw.expect(page.locator("#prepare-score")).to_be_disabled()
    assert not upstream.yue_requests


async def test_hidden_unfinished_ace_duration_can_be_recovered_after_yue_saves_and_planning(studio, upstream):
    page = studio
    await page.locator("#request").fill("Вальс")
    await page.locator("#create-draft").click()
    duration = page.locator("#brief-duration")
    await duration.fill("150")
    await pw.expect(page.locator("#save-status")).to_have_text("Сохранено")
    await duration.fill("0")
    await change_engine(page, "yue2")
    await pw.expect(duration).to_be_hidden()
    async with page.expect_response(lambda r: r.request.method == "PUT" and "/api/drafts/" in r.url) as save:
        await page.locator("#brief-lyrics").fill("Вечерний вальс")
    assert (await save.value).ok and (await save.value).request.post_data_json["brief"]["duration"] == 150
    async with page.expect_response("**/score") as plan:
        await page.locator("#prepare-score").click()
    assert (await plan.value).ok and (await plan.value).request.post_data_json["brief"]["duration"] == 150
    await page.reload()
    await pw.expect(page.locator("#score-estimate")).to_contain_text("0:08")
    await change_engine(page, "ace_step")
    await pw.expect(duration).to_be_visible()
    await pw.expect(duration).to_have_value("0")
    await duration.fill("170")
    await pw.expect(page.locator("#save-status")).to_have_text("Сохранено")
    await page.reload()
    await pw.expect(duration).to_have_value("170")

    pending = asyncio.Event()
    resume = asyncio.Event()

    async def hold_valid_save(route):
        if route.request.method == "PUT" and route.request.post_data_json["brief"]["duration"] == 180:
            pending.set()
            await resume.wait()
        await route.continue_()

    await page.route("**/api/drafts/*", hold_valid_save)
    await duration.fill("180")
    try:
        await asyncio.wait_for(pending.wait(), 5)
        await duration.fill("601")
        await change_engine(page, "yue2")
        await pw.expect(duration).to_be_hidden()
        upstream.finish_track.set()
        async with page.expect_response("**/approve") as approval:
            await page.locator("#approve-draft").click()
            resume.set()
    finally:
        resume.set()
    assert (await approval.value).ok and (await approval.value).request.post_data_json["brief"]["duration"] == 180
