"""Local catalog and editor helpers."""

import asyncio
import re

import pytest

from app.song_catalog import song_catalog


def test_review_catalog_is_complete_and_separated_by_mode():
    catalog = song_catalog()
    assert len(catalog["examples"]) == len(set(catalog["examples"])) >= 30
    for mode, minimum in (("vocal", 45), ("instrumental", 20)):
        groups = catalog["styles"][mode]
        presets = [preset for group in groups for preset in group["presets"]]
        assert len(presets) == len({preset["name"] for preset in presets}) >= minimum
        for preset in presets:
            prompt = preset["prompt"]
            assert prompt.isascii() and 8 <= len(prompt.split(", ")) <= 14
            assert isinstance(preset["bpm"], int) and 60 <= preset["bpm"] <= 180
            assert preset["time"] in {"2", "3", "4", "6"}


async def test_vocal_preset_replaces_style_and_rhythm_and_undo_restores_edits(studio, upstream):
    expect = pytest.importorskip("playwright.async_api").expect
    page = studio
    await page.get_by_label("О чём будет песня?").fill("Регги про садовода")
    await page.get_by_role("button", name="Создать черновик").click()
    style = page.get_by_label("Стиль и звучание")
    bpm = page.get_by_label("Темп, BPM")
    meter = page.get_by_role("combobox", name="Размер", exact=True)
    genre = page.get_by_label("Жанр", exact=True)
    subgenre = page.get_by_label("Поджанр", exact=True)
    apply_style = page.get_by_role("button", name="Подставить стиль")
    await genre.select_option(label="Регги и ска")
    await subgenre.select_option(label="Рутс-регги")
    await apply_style.click()
    await expect(style).to_have_value(re.compile("^roots reggae,"))
    await expect(bpm).to_have_value("76")
    await expect(meter).to_have_value("4")
    original = await style.input_value()
    await bpm.fill("81")
    await meter.select_option("3")
    await genre.select_option(label="Метал")
    await subgenre.select_option(label="Пауэр-метал")
    await expect(style).to_have_value(original)
    await expect(bpm).to_have_value("81")
    await expect(meter).to_have_value("3")
    await apply_style.click()
    await expect(style).to_have_value(re.compile("^power metal,"))
    await expect(bpm).to_have_value("176")
    await expect(meter).to_have_value("4")
    await page.get_by_role("button", name="Вернуть прежний стиль").click()
    await expect(style).to_have_value(original)
    await expect(bpm).to_have_value("81")
    await expect(meter).to_have_value("3")
    await apply_style.click()
    await page.locator("#approve-draft").click()
    async with asyncio.timeout(5):
        while not upstream.submissions:
            await asyncio.sleep(0.02)
    submitted, = upstream.submissions
    assert submitted["prompt"].startswith("power metal,")
    assert (submitted["bpm"], submitted["time_signature"]) == (176, "4")


async def test_instrumental_preset_reapplies_rhythm_and_persists_after_reload(studio):
    expect = pytest.importorskip("playwright.async_api").expect
    page = studio
    await page.get_by_label("О чём будет песня?").fill("Кельтская баллада")
    await page.get_by_role("button", name="Создать черновик").click()
    style = page.get_by_label("Стиль и звучание")
    bpm = page.get_by_label("Темп, BPM")
    meter = page.get_by_role("combobox", name="Размер", exact=True)
    genre = page.get_by_label("Жанр", exact=True)
    subgenre = page.get_by_label("Поджанр", exact=True)
    apply_style = page.get_by_role("button", name="Подставить стиль")
    await genre.select_option(label="Фолк и традиционная музыка")
    await subgenre.select_option(label="Кельтский фолк")
    await apply_style.click()
    await expect(meter).to_have_value("6")
    await page.get_by_role("checkbox", name="Инструментал (без вокала)").check()
    await expect(style).to_have_value(re.compile("^Celtic folk,"))
    await genre.select_option(label="Клубная электроника без вокала")
    await subgenre.select_option(label="Детройт-техно")
    await apply_style.click()
    await expect(style).to_have_value(re.compile("^Detroit techno,"))
    await expect(bpm).to_have_value("132")
    await expect(meter).to_have_value("4")
    await bpm.fill("91")
    await meter.select_option("2")
    await apply_style.click()
    await expect(page.locator("#save-status")).to_have_text("Сохранено")
    await page.reload()
    await expect(style).to_have_value(re.compile("^Detroit techno,"))
    await expect(bpm).to_have_value("132")
    await expect(meter).to_have_value("4")
    assert await genre.locator("option").count() == 4


async def test_example_timing_round_and_user_input(studio):
    page = studio
    expect = pytest.importorskip("playwright.async_api").expect
    await page.clock.install()
    await page.reload()
    field = page.get_by_label("О чём будет песня?")
    shortcut = page.get_by_role("button", name="Рискнуть")
    examples = song_catalog()["examples"]
    # A full example takes under five seconds to type and remains visible for fifteen.
    await page.clock.run_for(5500)
    first = await field.get_attribute("placeholder")
    assert first in examples
    await expect(shortcut).to_be_visible()
    await page.clock.run_for(9000)
    assert await field.get_attribute("placeholder") == first
    await page.clock.run_for(11000)
    following = await field.get_attribute("placeholder")
    assert following in examples and following != first
    assert await field.input_value() == ""
    await field.fill("Моя идея")
    await field.blur()
    await page.clock.fast_forward(30000)
    assert await field.input_value() == "Моя идея" and await field.get_attribute("placeholder") == ""
    await expect(shortcut).to_be_hidden()
    await page.reload()
    await expect(field).to_have_value("Моя идея")
    await expect(shortcut).to_be_hidden()
    await field.fill("")
    await page.clock.fast_forward(30000)
    assert await field.get_attribute("placeholder") == ""
    await field.blur()
    await page.clock.run_for(5500)
    assert await field.get_attribute("placeholder") in examples
    await expect(shortcut).to_be_visible()


async def test_use_example_submits_complete_current_prompt_once(studio, upstream):
    expect = pytest.importorskip("playwright.async_api").expect
    examples = ["Марш о коте, который проспал свой первый концерт",
                "Серенада о трамвае, который мечтал научиться летать"]
    response = await studio.request.patch("/api/admin/settings", data={"changes": {"REQUEST_EXAMPLES": examples}})
    assert response.ok
    await studio.clock.install(time="2026-01-01T10:00:00Z")
    await studio.clock.pause_at("2026-01-01T10:00:01Z")
    await studio.reload()
    await studio.clock.run_for(150)
    field = studio.get_by_label("О чём будет песня?")
    partial = await field.get_attribute("placeholder")
    current, = [example for example in examples if example.startswith(partial)]
    assert 0 < len(partial) < len(current)
    pending = asyncio.Event()
    resume = asyncio.Event()
    requests = []

    async def hold_draft(route):
        requests.append(route.request.post_data_json["request"])
        pending.set()
        await resume.wait()
        await route.continue_()

    await studio.route("**/api/drafts", hold_draft)
    shortcut = studio.get_by_role("button", name="Рискнуть")
    try:
        await shortcut.click()
        await asyncio.wait_for(pending.wait(), 5)
        await expect(field).to_have_value(current)
        await expect(shortcut).to_be_hidden()
        await expect(studio.locator("#create-draft")).to_be_disabled()
        await studio.locator("#request-form").evaluate("form => form.requestSubmit()")
        # If the user clears the field while waiting, the suggestion can appear but cannot submit again.
        await field.fill("")
        await field.blur()
        await expect(shortcut).to_be_disabled()
        await shortcut.evaluate("button => button.click()")
    finally:
        resume.set()
    await expect(studio.locator("#draft-request")).to_have_text(current)
    await expect(shortcut).to_be_enabled()
    assert requests == [current]
    assert len((await (await studio.request.get("/api/state")).json())["drafts"]) == 1
    assert upstream.submissions == []


async def test_use_example_stays_hidden_for_empty_catalog(studio):
    expect = pytest.importorskip("playwright.async_api").expect
    response = await studio.request.patch("/api/admin/settings", data={"changes": {"REQUEST_EXAMPLES": []}})
    assert response.ok
    await studio.reload()
    await expect(studio.get_by_role("button", name="Рискнуть")).to_be_hidden()
    await studio.get_by_label("О чём будет песня?").fill("Свой текст")
    await studio.get_by_role("button", name="Создать черновик").click()
    await expect(studio.locator("#draft-request")).to_have_text("Свой текст")
