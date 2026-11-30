"""Local catalog and editor helpers."""

import re

import pytest

from app.song_catalog import song_catalog


def test_review_catalog_is_complete_and_separated_by_mode():
    catalog = song_catalog()
    assert len(catalog["examples"]) == len(set(catalog["examples"])) >= 30
    for mode, minimum in (("vocal", 45), ("instrumental", 20)):
        groups = catalog["styles"][mode]
        presets = [preset for group in groups for preset in group["presets"]]
        assert len(presets) == len(dict(presets)) >= minimum
        for _, prompt in presets:
            assert prompt.isascii() and 8 <= len(prompt.split(", ")) <= 14


async def test_style_application_undo_and_instrumental_filter(studio):
    expect = pytest.importorskip("playwright.async_api").expect
    page = studio
    await page.get_by_label("О чём будет песня?").fill("Рок про садовода")
    await page.get_by_role("button", name="Создать черновик").click()
    style = page.get_by_label("Стиль и звучание")
    await expect(style).to_be_visible()
    original = await style.input_value()
    genre = page.get_by_label("Жанр", exact=True)
    subgenre = page.get_by_label("Поджанр", exact=True)
    await genre.select_option(label="Поп")
    await subgenre.select_option(label="Синти-поп")
    await expect(style).to_have_value(original)
    await page.get_by_role("button", name="Подставить стиль").click()
    await expect(style).to_have_value(re.compile("^synth-pop,"))
    await page.get_by_role("button", name="Вернуть прежний стиль").click()
    await expect(style).to_have_value(original)
    await page.get_by_role("checkbox", name="Инструментал (без вокала)").check()
    await expect(style).to_have_value(original)
    await genre.select_option(label="Клубная электроника без вокала")
    await subgenre.select_option(label="Детройт-техно")
    await page.get_by_role("button", name="Подставить стиль").click()
    await expect(style).to_have_value(re.compile("^Detroit techno,"))
    await expect(page.locator("#save-status")).to_have_text("Сохранено")
    await page.reload()
    await expect(style).to_have_value(re.compile("^Detroit techno,"))
    assert await genre.locator("option").count() == 4


async def test_example_timing_round_and_user_input(studio):
    page = studio
    await page.clock.install()
    await page.reload()
    field = page.get_by_label("О чём будет песня?")
    examples = song_catalog()["examples"]
    # A full example takes under five seconds to type and remains visible for fifteen.
    await page.clock.run_for(5500)
    first = await field.get_attribute("placeholder")
    assert first in examples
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
    await field.fill("")
    await page.clock.fast_forward(30000)
    assert await field.get_attribute("placeholder") == ""
    await field.blur()
    await page.clock.run_for(5500)
    assert await field.get_attribute("placeholder") in examples
