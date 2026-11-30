"""Browser acceptance for notification sounds and playback of completed songs."""

import asyncio
import re

import pytest

pw = pytest.importorskip("playwright.async_api", reason="Install the browser test extra to run Chromium tests")


async def submit_song(page, title):
    await page.locator("#request").fill(title)
    await page.locator("#create-draft").click()
    await page.locator("#approve-draft").click()
    await pw.expect(page.locator("#draft-panel")).to_be_hidden()


async def configure_audio(page, sound, autoplay):
    await page.locator("#open-settings").click()
    await page.locator("#setting-sound").select_option(sound)
    await page.locator("#setting-autoplay").set_checked(autoplay)
    await page.get_by_role("button", name="Сохранить", exact=True).click()
    await pw.expect(page.locator("#settings-dialog")).to_be_hidden()


# Observe the native player and Web Audio graph while letting both produce audio.
AUDIO_OBSERVER = """() => {
    window.heard = {notes: [], tracks: []};
    const player = document.querySelector("#player");
    player.addEventListener("play", () => heard.tracks.push(document.querySelector("#player-title").textContent));
    const start = OscillatorNode.prototype.start;
    OscillatorNode.prototype.start = function(...args) {
        heard.notes.push(this.frequency.value);
        return start.apply(this, args);
    };
}"""


async def test_manual_playback_keeps_three_completions_in_order_across_mode_changes(studio, upstream):
    page = studio
    upstream.held_tasks.update({1, 2, 3})
    await configure_audio(page, "bell", False)
    await page.evaluate(AUDIO_OBSERVER)
    await submit_song(page, "Первая")
    await submit_song(page, "Вторая")
    await submit_song(page, "Третья")
    # A browser can suspend the audio context between approval and completion.
    await page.evaluate("audioEngine().suspend()")
    upstream.held_tasks.remove(1)
    player = page.locator("#player")
    title = page.locator("#player-title")
    await pw.expect(title).to_have_text("Первая", timeout=10000)
    assert await player.evaluate("p => p.paused")
    await page.wait_for_function("heard.notes.length === 1", timeout=3000)
    assert await page.evaluate("heard") == {"notes": [880], "tracks": []}

    upstream.held_tasks.remove(2)
    await pw.expect(page.locator("#history-count")).to_have_text("2", timeout=10000)
    await pw.expect(title).to_have_text("Первая")
    assert await page.evaluate("heard") == {"notes": [880, 880], "tracks": []}

    await player.evaluate("p => {p.defaultPlaybackRate = 0.25; p.playbackRate = 0.25}")
    await player.press("Space")
    await page.wait_for_function("document.querySelector('#player').currentTime > 0")
    await player.evaluate("p => p.pause()")
    upstream.held_tasks.remove(3)
    await pw.expect(page.locator("#history-count")).to_have_text("3", timeout=10000)
    await pw.expect(title).to_have_text("Первая")
    assert await player.evaluate("p => p.paused")
    assert await page.evaluate("heard") == {"notes": [880, 880, 880], "tracks": ["Первая"]}

    await player.press("Space")
    await player.evaluate("p => {p.currentTime = p.duration - 0.05; p.playbackRate = 1}")
    await pw.expect(title).to_have_text("Вторая")
    assert await player.evaluate("p => p.paused")
    await configure_audio(page, "bell", True)
    await page.wait_for_function("heard.tracks.at(-1) === 'Вторая'")
    await configure_audio(page, "bell", False)
    await player.evaluate("p => {p.currentTime = p.duration - 0.05; p.playbackRate = 1}")
    await pw.expect(title).to_have_text("Третья")
    assert await player.evaluate("p => p.paused")
    assert await page.evaluate("heard") == {"notes": [880, 880, 880], "tracks": ["Первая", "Первая", "Вторая"]}


async def test_autoplay_finishes_two_songs_in_order_with_the_signal_disabled(studio):
    page = studio
    await configure_audio(page, "off", True)
    await page.evaluate(AUDIO_OBSERVER)
    await submit_song(page, "Первая")
    await submit_song(page, "Вторая")
    await page.wait_for_function(
        "heard.tracks.length === 2 && document.querySelector('#player').ended", timeout=15000
    )
    assert await page.evaluate("heard") == {"notes": [], "tracks": ["Первая", "Вторая"]}


async def test_reload_recovers_a_completion_without_replaying_history(studio, upstream):
    page = studio
    await configure_audio(page, "bell", True)
    upstream.held_tasks.add(1)
    await submit_song(page, "Во время перезагрузки")
    await pw.expect(page.locator("#queue-count")).to_have_text("1")
    await page.goto("about:blank")
    upstream.held_tasks.clear()
    async with asyncio.timeout(10):
        while True:
            state = await (await page.request.get("/api/state")).json()
            if state["jobs"][0]["status"] == "ready":
                break
            await asyncio.sleep(0.05)
    await page.add_init_script(f'document.addEventListener("DOMContentLoaded", {AUDIO_OBSERVER})')
    await page.goto("/")
    await pw.expect(page.locator("#player-title")).to_have_text("Во время перезагрузки")
    # A fresh document may need a user gesture before the browser allows audio.
    await page.locator("#player-title").click()
    await page.wait_for_function("heard.notes.length === 1", timeout=3000)
    assert await page.evaluate("heard.notes") == [880]
    # A second reload sees the same completed job as history.
    await page.reload()
    await pw.expect(page.locator("#history-count")).to_have_text("1")
    await pw.expect(page.locator("#player")).not_to_have_attribute("src", re.compile(".+"))
    assert await page.evaluate("heard") == {"notes": [], "tracks": []}
