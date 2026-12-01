"""Private draft review, manual approval and accounting with offline providers."""

import asyncio
from contextlib import asynccontextmanager

import httpx

from app.config import Settings
from app.main import create_app
from tests.test_studios import make_draft


FINDING = {"line": 2, "quote": "Кот проспал", "occurrence": 1,
           "reason": "Реплика обращена к персонажу песни.", "basis": "streamer"}


@asynccontextmanager
async def signed_in(directory, upstream):
    config = Settings(directory, "http://ace.test", "ace-test", "router-test",
                      "example/songwriter", "owner", "owner-pass")
    app = create_app(config, transport=upstream.transport(), poll_interval=0.01)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test") as client,
    ):
        assert (await client.post("/login", data={"username": "owner", "password": "owner-pass"})).status_code == 303
        yield app, client


async def wait_review(client, key, status):
    async with asyncio.timeout(5):
        while True:
            state = (await client.get("/api/state")).raise_for_status().json()
            song = next(draft for draft in state["drafts"] if draft["id"] == key)
            if song["review"] and song["review"]["status"] == status:
                return song
            await asyncio.sleep(.01)


async def test_vocal_review_regeneration_variant_and_usage_survive_restart(tmp_path, upstream):
    upstream.review_findings = [FINDING]
    upstream.held_tasks.add(1)
    async with signed_in(tmp_path, upstream) as (_, client):
        draft = await make_draft(client, "Песня про кота")
        key = draft["id"]
        lyrics = draft["brief"]["lyrics"]
        path = "/api/drafts/" + key
        assert draft["review"]["status"] == "pending"
        checked = await wait_review(client, key, "flagged")
        assert checked["review"]["findings"] == [FINDING]
        assert checked["usage"] == {"total_tokens": 230, "cost_usd": "0.0013"}
        assert upstream.reviews == [lyrics] and not upstream.submissions

    async with signed_in(tmp_path, upstream) as (_, client):
        assert (await wait_review(client, key, "flagged"))["review"] == checked["review"]
        assert upstream.reviews == [lyrics]
        upstream.review_findings = []
        regenerated = (await client.post(path + "/regenerate")).raise_for_status().json()
        assert regenerated["review"]["status"] == "pending"
        rechecked = await wait_review(client, key, "clean")
        assert upstream.reviews == [lyrics, regenerated["brief"]["lyrics"]]
        assert not upstream.submissions
        assert rechecked["usage"] == {"total_tokens": 460, "cost_usd": "0.0026"}

        assert (await client.post(path + "/approve", json={"brief": regenerated["brief"]})).is_success
        history = "/api/history/" + key
        assert (await client.get(history)).json()["usage"] == rechecked["usage"]
        variant = (await client.post(history + "/variant")).raise_for_status().json()
        assert variant["review"]["status"] == "pending"
        assert (await wait_review(client, variant["id"], "clean"))["usage"] == {"total_tokens": 30, "cost_usd": "0.0001"}
        assert upstream.reviews == [lyrics, regenerated["brief"]["lyrics"], variant["brief"]["lyrics"]]
        assert [job["id"] for job in (await client.get("/api/state")).json()["jobs"]] == [key]


async def test_interrupted_review_can_be_retried_after_restart(tmp_path, upstream, monkeypatch):
    started = asyncio.Event()
    handle = upstream.handle

    async def hold_first_review_response(request):
        previous = len(upstream.reviews)
        response = handle(request)
        if len(upstream.reviews) > previous and not started.is_set():
            started.set()
            # The provider already received the request, but the client never gets the usage.
            await asyncio.Event().wait()
        return response

    monkeypatch.setattr(upstream, "handle", hold_first_review_response)
    async with signed_in(tmp_path, upstream) as (_, client):
        draft = await make_draft(client, "Проверка прерывается")
        key = draft["id"]
        await asyncio.wait_for(started.wait(), timeout=5)

    async with signed_in(tmp_path, upstream) as (_, client):
        lyrics = draft["brief"]["lyrics"]
        interrupted = await wait_review(client, key, "error")
        assert interrupted["brief"] == draft["brief"]
        assert interrupted["usage"] is None
        assert upstream.reviews == [lyrics] and not upstream.submissions
        retry = await client.post(f"/api/drafts/{key}/review", json={"lyrics": lyrics})
        assert retry.raise_for_status().json()["status"] == "clean"
        assert (await wait_review(client, key, "clean"))["usage"] == {"total_tokens": None, "cost_usd": None}
        assert upstream.reviews == [lyrics, lyrics] and not upstream.submissions


async def test_hidden_instrumental_words_are_never_reviewed(tmp_path, upstream):
    upstream.instrumental = True
    upstream.held_tasks.add(1)
    async with signed_in(tmp_path, upstream) as (_, client):
        draft = await make_draft(client, "Техно без слов")
        path = "/api/drafts/" + draft["id"]
        edit = {**draft["brief"], "lyrics": "Текст, сохранённый для вокального режима"}
        assert (await client.put(path, json={"brief": edit})).is_success
        regenerated = (await client.post(path + "/regenerate")).raise_for_status().json()
        assert regenerated["brief"]["lyrics"] == edit["lyrics"] and regenerated["review"] is None
        assert (await client.post(path + "/approve", json={"brief": regenerated["brief"]})).is_success
        variant = (await client.post("/api/history/" + draft["id"] + "/variant")).raise_for_status().json()
        assert variant["brief"]["instrumental"] and variant["review"] is None
        assert upstream.reviews == []


async def test_review_is_private_and_error_can_be_retried_or_approved(tmp_path, upstream):
    upstream.review_status = 503
    upstream.held_tasks.add(1)
    async with signed_in(tmp_path, upstream) as (app, client):
        draft = await make_draft(client, "Моя песня")
        path = "/api/drafts/" + draft["id"]
        lyrics = draft["brief"]["lyrics"]
        await wait_review(client, draft["id"], "error")
        credentials = {"username": "artist", "password": "artist-pass"}
        assert (await client.post("/api/admin/users", json=credentials)).is_success
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test") as other:
            assert (await other.post(path + "/review", json={"lyrics": lyrics})).status_code == 401
            assert (await other.post("/login", data=credentials)).status_code == 303
            assert (await other.post(path + "/review", json={"lyrics": lyrics})).status_code == 404
            assert (await other.get("/api/state")).json()["drafts"] == []
        assert upstream.reviews == [lyrics] and not upstream.submissions

        upstream.review_status = 200
        retried = (await client.post(path + "/review", json={"lyrics": lyrics})).raise_for_status().json()
        assert retried["status"] == "clean"
        upstream.review_status = 503
        retry = (await client.post(path + "/review", json={"lyrics": lyrics})).raise_for_status().json()
        assert retry["status"] == "error" and not upstream.submissions
        assert (await client.post(path + "/approve", json={"brief": draft["brief"]})).is_success
        assert (await client.get("/api/history/" + draft["id"])).json()["payload"]["lyrics"] == lyrics


async def test_late_review_cannot_restore_findings_after_edit(tmp_path, upstream, monkeypatch):
    upstream.review_findings = [FINDING]
    async with signed_in(tmp_path, upstream) as (app, client):
        started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        review = app.state.runtime.review_client.review_lyrics
        updated_lyrics = "Кот поёт совсем другие слова"

        async def hold_original(lyrics, **kwargs):
            if lyrics == updated_lyrics:
                return await review(lyrics, **kwargs)
            started.set()
            try:
                await release.wait()
                return await review(lyrics, **kwargs)
            finally:
                finished.set()

        monkeypatch.setattr(app.state.runtime.review_client, "review_lyrics", hold_original)
        async with asyncio.timeout(5):
            song = await make_draft(client, "Первое выступление")
            key = song["id"]
            path = "/api/drafts/" + key
            try:
                await started.wait()
                edit = {**song["brief"], "lyrics": updated_lyrics}
                changed = (await client.put(path, json={"brief": edit})).raise_for_status().json()
                assert not (changed["review"] or {}).get("findings")
            finally:
                release.set()
            await finished.wait()
            result = (await client.get("/api/state")).json()["drafts"][0]
            assert result["brief"]["lyrics"] == updated_lyrics and not (result["review"] or {}).get("findings")
            assert result["usage"] == {"total_tokens": 230, "cost_usd": "0.0013"}
            upstream.review_findings = []
            retried = (await client.post(path + "/review", json={"lyrics": updated_lyrics})).raise_for_status().json()
            assert retried["status"] == "clean"
            assert (await wait_review(client, key, "clean"))["usage"] == {"total_tokens": 260, "cost_usd": "0.0014"}
            assert not upstream.submissions


async def test_direct_approval_waits_for_review_of_exact_submitted_words(tmp_path, upstream, monkeypatch):
    upstream.held_tasks.add(1)
    async with signed_in(tmp_path, upstream) as (app, client):
        song = await make_draft(client, "Жду финальную редакцию")
        key = song["id"]
        await wait_review(client, key, "clean")
        edited = {**song["brief"], "lyrics": "[Verse]\nКот проспал новую репетицию"}
        upstream.review_findings = [FINDING]
        started, release = asyncio.Event(), asyncio.Event()
        review = app.state.runtime.review_client.review_lyrics

        async def hold_approval_review(lyrics, **kwargs):
            assert lyrics == edited["lyrics"]
            started.set()
            await release.wait()
            return await review(lyrics, **kwargs)

        monkeypatch.setattr(app.state.runtime.review_client, "review_lyrics", hold_approval_review)
        async with asyncio.timeout(5):
            approval = asyncio.create_task(client.post(f"/api/drafts/{key}/approve", json={"brief": edited}))
            try:
                await started.wait()
                assert (await client.get("/api/state")).json()["jobs"] == []
                assert not upstream.submissions
            finally:
                release.set()
                response = await approval
        assert response.is_success
        saved = (await client.get("/api/history/" + key)).raise_for_status().json()
        assert saved["payload"]["lyrics"] == edited["lyrics"]
        assert saved["usage"] == {"total_tokens": 260, "cost_usd": "0.0014"}
        assert upstream.reviews == [song["brief"]["lyrics"], edited["lyrics"]]


async def test_approval_preserves_style_changed_in_another_tab_while_reviewing(tmp_path, upstream, monkeypatch):
    async with signed_in(tmp_path, upstream) as (app, client):
        song = await make_draft(client, "Песня для двух вкладок")
        key = song["id"]
        path = "/api/drafts/" + key
        await wait_review(client, key, "clean")
        words = {**song["brief"], "lyrics": "Мы переписали этот припев"}
        (await client.put(path, json={"brief": words})).raise_for_status()
        started, release = asyncio.Event(), asyncio.Event()
        review = app.state.runtime.review_client.review_lyrics

        async def hold_review(lyrics, **kwargs):
            started.set()
            await release.wait()
            return await review(lyrics, **kwargs)

        monkeypatch.setattr(app.state.runtime.review_client, "review_lyrics", hold_review)
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test",
                              cookies=client.cookies) as second_tab,
        ):
            approval = asyncio.create_task(client.post(path + "/approve", json={"brief": words}))
            try:
                await started.wait()
                restyled = {**words, "style": "slow jazz waltz with upright bass"}
                (await second_tab.put(path, json={"brief": restyled})).raise_for_status()
            finally:
                release.set()
                response = await approval
        assert response.status_code == 409
        state = (await client.get("/api/state")).raise_for_status().json()
        assert state["drafts"][0]["brief"] == restyled
        assert state["drafts"][0]["usage"] == {"total_tokens": 260, "cost_usd": "0.0014"}
        assert not state["jobs"] and not upstream.submissions


async def test_delayed_review_for_revision_before_regeneration_is_not_billed(tmp_path, upstream):
    async with signed_in(tmp_path, upstream) as (_, client):
        song = await make_draft(client, "Старая и новая редакции")
        key = song["id"]
        path = "/api/drafts/" + key
        await wait_review(client, key, "clean")
        old_brief = {**song["brief"], "lyrics": "Слова из прошлой редакции"}
        old = (await client.put(path, json={"brief": old_brief})).raise_for_status().json()
        regenerated = (await client.post(path + "/regenerate")).raise_for_status().json()
        assert regenerated["revision"] > old["revision"]
        assert regenerated["brief"]["lyrics"] != old_brief["lyrics"]
        checked = await wait_review(client, key, "clean")
        stale = await client.post(path + "/review", json={"lyrics": old_brief["lyrics"], "revision": old["revision"]})
        assert stale.status_code == 409
        current = (await client.get("/api/state")).raise_for_status().json()["drafts"][0]
        assert current["review"] == checked["review"] and current["usage"] == checked["usage"]
        assert upstream.reviews == [song["brief"]["lyrics"], regenerated["brief"]["lyrics"]]


async def test_discard_while_checking_model_skips_the_paid_review(tmp_path, upstream, monkeypatch):
    async with signed_in(tmp_path, upstream) as (app, client):
        song = await make_draft(client, "Проверка модели задержалась")
        key = song["id"]
        path = "/api/drafts/" + key
        await wait_review(client, key, "clean")
        started, release = asyncio.Event(), asyncio.Event()

        async def hold_model_check():
            started.set()
            await release.wait()

        monkeypatch.setattr(app.state.runtime, "ensure_review_model", hold_model_check)
        async with asyncio.timeout(5):
            retry = asyncio.create_task(client.post(path + "/review", json={"lyrics": song["brief"]["lyrics"]}))
            try:
                await started.wait()
                (await client.delete(path)).raise_for_status()
            finally:
                release.set()
                response = await retry
        assert response.status_code == 409
        assert upstream.reviews == [song["brief"]["lyrics"]]
        assert not upstream.submissions
