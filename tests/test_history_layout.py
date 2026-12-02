"""Verify that the full score download has its own space in an expanded history entry."""

import pytest

pw = pytest.importorskip("playwright.async_api")


async def test_score_download_stays_below_history_content(studio):
    lyrics = "[Verse]\n" + ("ДлинноеСлово" * 24 + "\n") * 6
    abc = "M:4/4\nL:1/16\nQ:1/4=111\nK:C\n[V:Vocal] " + "C4D4E4F4|" * 30 + "\n[V:Ins] " + "z16|" * 30 + "\n"
    state = await (await studio.request.get("/api/state")).json()
    state["history"] = [{"id": "layout", "request": "Проверка партитуры", "status": "ready", "deletable": False,
                         "engine": "yue2", "created_at": 1700000000, "duration_seconds": 18,
                         "owner_name": "artist", "is_own": False}]
    detail = {
        "engine": "yue2", "has_score": True, "lyrics": lyrics,
        "brief": {"style": "calm pop", "lyrics": lyrics, "bpm": 111, "instrumental": False,
                  "time": "4", "duration": None, "language": "ru"},
        "score_parameters": {"tempo": 111, "meter": "4/4", "bars": 30, "duration_seconds": 64.86,
                             "intro_bars": 0, "trimmed_bars": 4, "trim_intro_blocks": 1},
        "payload": {"model": "yue2", "request": {"lyrics": lyrics, "seed": 17,
                    "options": {"abc": abc, "style": "calm pop", "num_inference_steps": 8}}},
    }
    await studio.route("**/api/state", lambda route: route.fulfill(json=state))
    await studio.route("**/api/history/layout", lambda route: route.fulfill(json=detail))
    await studio.reload()
    await studio.locator(".history-details > summary").click()
    content = studio.locator(".history-content")
    link = content.get_by_role("link", name="Скачать партитуру ABC")
    await pw.expect(link).to_be_visible()
    for width in (960, 360):
        await studio.set_viewport_size({"width": width, "height": 800})
        for opened in (False, True):
            for summary in await content.locator("details > summary").all():
                if await summary.evaluate("s => s.parentElement.open") != opened:
                    await summary.click()
            bounds = await link.evaluate("""link => {
                const container = link.closest(".history-content");
                const box = link.getBoundingClientRect();
                const frame = container.getBoundingClientRect();
                const previous = link.previousElementSibling.getBoundingClientRect();
                return {gap: box.top - previous.bottom, bottom: frame.bottom - box.bottom,
                        left: box.left - frame.left, right: frame.right - box.right,
                        overflow: container.scrollWidth - container.clientWidth, rightEdge: frame.right};
            }""")
            assert bounds["gap"] >= 8
            assert min(bounds["bottom"], bounds["left"], bounds["right"]) >= 0
            assert bounds["overflow"] <= 1
            assert bounds["rightEdge"] <= width
