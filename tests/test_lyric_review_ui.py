"""Lyric review in a real browser with an offline provider."""

import asyncio

import pytest

pw = pytest.importorskip("playwright.async_api", reason="Install the browser test extra to run Chromium tests")


async def test_review_marks_exact_occurrence_and_keeps_generation_manual(studio, upstream):
    page = studio
    approve = page.locator("#approve-draft")
    words = page.locator("#brief-lyrics")
    status = page.locator("#lyric-review-status")
    field = page.locator("#lyrics-field")
    retry = page.locator("#review-lyrics")
    await page.locator("#request").fill("Тестовая песня")
    await page.locator("#create-draft").click()
    await pw.expect(status).to_have_text("Рисков в тексте не найдено")
    assert len(upstream.reviews) == 1
    clean_border = await words.evaluate("e => getComputedStyle(e).borderTopColor")

    line = "Снова строка 🎷 и снова строка"
    song = "\n".join(["[Verse]", line, *["Тихий припев повторяется и снова звучит. " * 3] * 8, "[Chorus]", line])
    finding = {"quote": "строка", "source": "L", "before": " 🎷 и снова ", "after": "",
               "scope": "one", "basis": "streamer", "reason": "В этой строке указано имя зрителя."}
    upstream.review_findings = [finding]
    await words.fill("Промежуточный текст")
    await words.fill("Ещё одна правка")
    await words.fill(song)
    await pw.expect(page.locator("#save-status")).to_have_text("Сохранено")
    # Leave the editor idle longer than the former 900 ms review timer.
    await asyncio.sleep(1.1)
    await pw.expect(field).to_have_attribute("data-review", "changed")
    await pw.expect(status).to_have_text("Внесены изменения.")
    await pw.expect(retry).to_have_text("Проверить ещё раз?")
    neutral_border = await page.locator("#brief-style").evaluate("e => getComputedStyle(e).borderTopColor")
    assert await words.evaluate("e => getComputedStyle(e).borderTopColor") not in {neutral_border, clean_border}
    await pw.expect(approve).to_be_enabled()
    assert len(upstream.reviews) == 1
    await retry.click()
    await pw.expect(field).to_have_attribute("data-review", "flagged")
    assert upstream.reviews[-1] == song and len(upstream.reviews) == 2
    mark = page.get_by_role("button", name="Замечание к строке 12 · строка")
    await words.evaluate("e => { e.scrollTop = e.scrollHeight }")
    await page.wait_for_function("""() => {
        const editor = document.querySelector('#brief-lyrics');
        return editor.scrollTop > 0 && editor.scrollTop === document.querySelector('#lyric-highlights').scrollTop;
    }""")
    await mark.click()
    comment = page.get_by_role("region", name="Причина замечания")
    await pw.expect(comment).to_contain_text(finding["reason"])
    await pw.expect(comment.get_by_role("link")).to_have_attribute("href", "https://the8bitdrummer.com/rules")
    await page.keyboard.press("Escape")
    await mark.focus()
    await page.keyboard.press("Enter")
    await pw.expect(comment).to_be_focused()
    await comment.get_by_role("button", name="Исправить фрагмент").click()
    assert await words.evaluate("e => e.selectionStart === e.value.lastIndexOf('строка') && e.selectionEnd === e.value.length")
    assert not upstream.submissions

    upstream.review_status = 503
    await retry.click()
    await pw.expect(field).to_have_attribute("data-review", "error")
    await pw.expect(mark).to_have_count(0)
    await pw.expect(approve).to_be_enabled()
    upstream.review_status = 200
    upstream.review_findings = []
    await retry.click()
    await pw.expect(status).to_have_text("Рисков в тексте не найдено")
    assert not upstream.submissions
    await words.fill("Последняя редакция прямо перед отправкой")
    await approve.click()
    await pw.expect(page.locator("#draft-panel")).to_be_hidden()
    await pw.expect(page.locator(".history-row")).to_have_count(1)
    assert len(upstream.reviews) == 4


async def test_reopened_flagged_draft_is_reviewed_once_while_a_previous_edit_is_saving(studio, upstream):
    words = studio.locator("#brief-lyrics")
    field = studio.locator("#lyrics-field")
    upstream.review_findings = [{"quote": "Кот", "source": "", "before": "", "after": " проспал", "scope": "all",
                                 "basis": "streamer", "reason": "Проверьте контекст строки."}]
    await studio.locator("#request").fill("Песня с замечанием")
    await studio.locator("#create-draft").click()
    await pw.expect(field).to_have_attribute("data-review", "flagged")
    await studio.reload()
    await pw.expect(field).to_have_attribute("data-review", "flagged")
    original = await words.input_value()

    pending = asyncio.Event()
    release = asyncio.Event()
    intermediate = "Первая редакция"
    final = "Слова без предупреждений"

    async def hold_saved_revision(route):
        if route.request.method == "PUT" and route.request.post_data_json["brief"]["lyrics"] == intermediate:
            response = await route.fetch()
            pending.set()
            await release.wait()
            await route.fulfill(response=response)
        else:
            await route.continue_()

    await studio.route("**/api/drafts/*", hold_saved_revision)
    upstream.review_findings = []
    try:
        await words.fill(intermediate)
        await asyncio.wait_for(pending.wait(), 5)
        await words.fill(final)
        await studio.locator("#review-lyrics").click()
    finally:
        release.set()
    await pw.expect(field).to_have_attribute("data-review", "clean")
    await pw.expect(studio.locator("#save-status")).to_have_text("Сохранено")
    await studio.reload()
    await pw.expect(words).to_have_value(final)
    await pw.expect(field).to_have_attribute("data-review", "clean")
    assert upstream.reviews == [original, final]


async def test_an_outdated_review_cannot_repaint_changed_words(studio, upstream):
    page = studio
    words = page.locator("#brief-lyrics")
    field = page.locator("#lyrics-field")
    await page.locator("#request").fill("Песня о двух версиях")
    await page.locator("#create-draft").click()
    await pw.expect(field).to_have_attribute("data-review", "clean")
    first = asyncio.Event()
    release = asyncio.Event()
    requests = []

    async def delayed(route):
        lyrics = route.request.post_data_json["lyrics"]
        requests.append(lyrics)
        if lyrics == "Первая строка":
            first.set()
            await release.wait()
            await route.fulfill(json={"status": "flagged", "findings": [
                {"line": 1, "quote": "строка", "occurrence": 1, "basis": "twitch", "reason": "Устаревшее замечание"},
            ]})
        else:
            await route.fulfill(json={"status": "clean", "findings": []})

    await page.route("**/api/drafts/*/review", delayed)
    try:
        await words.fill("Первая строка")
        await page.locator("#review-lyrics").click()
        await asyncio.wait_for(first.wait(), 5)
        await page.locator("#brief-bpm").press("Enter")
        await page.locator("#brief-form").evaluate("form => form.requestSubmit()")
        await pw.expect(page.locator("#draft-panel")).to_be_visible()
        assert not upstream.submissions
        await words.fill("Вторая строка")
        await pw.expect(field).to_have_attribute("data-review", "changed")
        async with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/review")):
            release.set()
        await pw.expect(page.locator("#save-status")).to_have_text("Сохранено")
        await pw.expect(field).to_have_attribute("data-review", "changed")
        await pw.expect(page.locator(".lyric-fragment")).to_have_count(0)
        assert requests == ["Первая строка"]
        await page.locator("#review-lyrics").click()
        await pw.expect(field).to_have_attribute("data-review", "clean")
        await pw.expect(page.locator(".lyric-fragment")).to_have_count(0)
        assert requests == ["Первая строка", "Вторая строка"]
    finally:
        release.set()


async def test_switching_drafts_only_restores_a_review_of_the_saved_words(studio, upstream):
    page = studio
    title = page.locator("#request")
    field = page.locator("#lyrics-field")
    words = page.locator("#brief-lyrics")
    picker = page.locator("#draft-picker")
    for label in ["Первая песня", "Вторая песня"]:
        await title.fill(label)
        await page.locator("#create-draft").click()
        await pw.expect(page.locator("#draft-request")).to_have_text(label)
        await pw.expect(field).to_have_attribute("data-review", "clean")

    lyrics = "Стример изменил слова перед переключением"
    upstream.review_findings = [{"quote": "слова", "source": "", "before": "", "after": "", "scope": "one",
                                 "basis": "twitch", "reason": "Проверьте контекст строки."}]
    await words.fill(lyrics)
    await picker.select_option(label="Первая песня")
    await pw.expect(page.locator("#draft-request")).to_have_text("Первая песня")
    await pw.expect(field).to_have_attribute("data-review", "clean")
    await picker.select_option(label="Вторая песня")
    await pw.expect(words).to_have_value(lyrics)
    await pw.expect(field).to_have_attribute("data-review", "changed")
    await page.reload()
    await pw.expect(words).to_have_value(lyrics)
    await asyncio.sleep(1.1)
    await pw.expect(field).to_have_attribute("data-review", "changed")
    assert len(upstream.reviews) == 2
    await page.locator("#review-lyrics").click()
    await pw.expect(field).to_have_attribute("data-review", "flagged")
    mark = page.get_by_role("button", name="Замечание к строке 1 · слова")
    await pw.expect(mark).to_be_visible()
    await page.reload()
    await pw.expect(mark).to_be_visible()
    assert upstream.reviews.count(lyrics) == 1
