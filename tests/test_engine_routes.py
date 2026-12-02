"""Approve and plan with a shared generator and private studio files."""

import asyncio
import base64
import io
import json
import wave
from contextlib import asynccontextmanager

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from tests.test_queue import BRIEF


SCORE = ("X:1\nM:4/4\nL:1/16\nQ:1/4=90\nK:C\n% intro\n[V:Vocal] z16|\n[V:Ins] C16|\n"
         "% verse\n[V:Vocal] A4B4c4d4|\n[V:Ins] Z|\n")


@asynccontextmanager
async def panel(directory, handle):
    settings = Settings(directory, "http://ace.test", "ace", "", "", "admin", "local-admin",
                        music_engine="yue2", yue_url="http://yue.test")
    app = create_app(settings, transport=httpx.MockTransport(handle), poll_interval=.02)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://panel.test"
    ) as client:
        await client.post("/login", data={"username": "admin", "password": "local-admin"})
        yield app, client


def yue_audio():
    wav = io.BytesIO()
    with wave.open(wav, "wb") as stream:
        stream.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\0" * 48000)
    return base64.b64encode(wav.getvalue()).decode()


async def test_score_render_and_one_shot_share_history_and_protect_files(tmp_path):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def service(req):
        assert req.url.host == "yue.test" and "authorization" not in req.headers
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "yue2"}]})
        assert req.url.path == "/v1/tasks/run"
        options = json.loads(req.content)["request"]["options"]
        calls.append(options)
        score = options.get("abc", SCORE)
        output = {"artifacts": [{"id": "score", "payload": base64.b64encode(score.encode()).decode()}]}
        if "stop_after" in options:
            started.set()
            await release.wait()
        else:
            output["audio"] = yue_audio()
        return httpx.Response(200, json=output)

    async with panel(tmp_path, service) as (app, client):
        for text in ("первый", "второй"):
            app.state.store.for_user("admin").create_draft(text, BRIEF)
        drafts = (await client.get("/api/state")).json()["drafts"]
        first, second = ["/api/drafts/" + d["id"] for d in drafts]
        payload = {"brief": BRIEF, "expected_engine": "yue2"}
        planning = asyncio.create_task(client.post(first + "/score", json=payload))
        try:
            await asyncio.wait_for(started.wait(), 3)
            blocked = await client.patch("/api/admin/settings", json={"changes": {"MUSIC_ENGINE": "ace_step"}})
            assert blocked.status_code == 409
        finally:
            release.set()
        score = (await planning).raise_for_status().json()
        assert score["intro_blocks"] == 1
        assert (await client.get("/api/state")).json()["drafts"][0]["score"] == score
        # A plain draft retains the one-shot generation path.
        (await client.post(second + "/approve", json=payload)).raise_for_status()
        render = {**payload, "score": {"id": score["id"], "tempo": 125, "meter": "3/4", "trim_intro_blocks": 1}}
        invalid = {**render, "score": {**render["score"], "meter": "1/502"}}
        assert (await client.post(first + "/approve", json=invalid)).status_code == 400
        assert app.state.store.for_user("admin").draft(drafts[0]["id"])["score"] == score
        (await client.post(first + "/approve", json=render)).raise_for_status()
        async with asyncio.timeout(6):
            while True:
                jobs = (await client.get("/api/state")).json()["jobs"]
                if len(jobs) == 2 and all(job["status"] == "ready" for job in jobs):
                    break
                await asyncio.sleep(.03)
        assert len(calls) == 3 and "abc" not in calls[1] and "Q:1/4=125" in calls[2]["abc"]
        assert "M:3/4" in calls[2]["abc"] and "% intro" not in calls[2]["abc"]
        track_id = drafts[0]["id"]
        path = "/api/history/" + track_id
        detail = (await client.get(path)).raise_for_status().json()
        assert detail["engine"] == "yue2" and detail["has_score"] and detail["lyrics"] == BRIEF["lyrics"]
        assert detail["brief"] == {**BRIEF, "instrumental": False}
        assert detail["payload"]["request"]["options"] == calls[2]
        assert detail["score_parameters"] == {"tempo": 125, "meter": "3/4", "bars": 1, "duration_seconds": 1.44,
                                              "intro_bars": 0, "trim_intro_blocks": 1, "trimmed_bars": 1}
        direct = (await client.get("/api/history/" + drafts[1]["id"])).raise_for_status().json()
        assert direct["score_parameters"] == {"tempo": 90, "meter": "4/4", "bars": 2,
                                              "duration_seconds": pytest.approx(5 + 1/3), "intro_bars": 1,
                                              "trim_intro_blocks": None, "trimmed_bars": None}
        assert (await client.get(path + "/score")).text == calls[2]["abc"]
        part = await client.get("/api/audio/" + track_id, headers={"Range": "bytes=0-3"})
        assert (part.status_code, part.headers["content-type"], part.content) == (206, "audio/flac", b"fLaC")
        credentials = {"username": "visitor", "password": "local-user"}
        (await client.post("/api/admin/users", json=credentials)).raise_for_status()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test") as other:
            await other.post("/login", data=credentials)
            assert (await other.get(path)).status_code == 404
            assert (await other.get(path + "/score")).status_code == 404
            assert (await other.get("/api/audio/" + track_id)).status_code == 404
            assert (await other.post("/api/admin/engine/resume", json={"token": "x"})).status_code == 403
        (await client.delete(path)).raise_for_status()
        assert (await client.get(path + "/score")).status_code == 404
        with app.state.queue._db() as db:
            assert db.execute("SELECT selection FROM jobs WHERE id=?", (track_id,)).fetchone()[0] is None


async def test_only_admin_and_owner_can_read_a_studios_flac_and_score(tmp_path):
    def service(req):
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "yue2"}]})
        assert req.url.path == "/v1/tasks/run"
        return httpx.Response(200, json={"audio": yue_audio(), "artifacts": [
            {"id": "score", "payload": base64.b64encode(SCORE.encode()).decode()}]})

    async with panel(tmp_path, service) as (app, admin):
        transport = httpx.ASGITransport(app=app)
        async with (
            httpx.AsyncClient(transport=transport, base_url="http://panel.test") as artist,
            httpx.AsyncClient(transport=transport, base_url="http://panel.test") as visitor,
        ):
            for name, client in [("artist", artist), ("visitor", visitor)]:
                credentials = {"username": name, "password": "local-user"}
                account = (await admin.post("/api/admin/users", json=credentials)).raise_for_status().json()
                assert (await client.post("/login", data=credentials)).status_code == 303
                client.headers["X-Studio-Id"] = account["id"]
            draft = app.state.store.for_user(artist.headers["X-Studio-Id"]).create_draft("Чужая песня", BRIEF)
            job_id = draft["id"]
            (await artist.post(f"/api/drafts/{job_id}/approve", json={"brief": BRIEF})).raise_for_status()
            async with asyncio.timeout(6):
                while (await artist.get("/api/state")).json()["jobs"][0]["status"] != "ready":
                    await asyncio.sleep(.03)

            listing = (await admin.get("/api/state")).json()
            assert listing["jobs"] == []
            assert [(job["id"], job["owner_name"]) for job in listing["history"]] == [(job_id, "artist")]
            other_state = await visitor.get("/api/state")
            assert other_state.json()["jobs"] == [] and job_id not in other_state.text
            assert "history" not in other_state.json()
            detail, audio = f"/api/history/{job_id}", f"/api/audio/{job_id}"
            for client in (artist, admin):
                assert (await client.get(detail)).raise_for_status().json()["has_score"]
                assert (await client.get(detail + "/score")).raise_for_status().text == SCORE
                part = await client.get(audio, headers={"Range": "bytes=0-3"})
                assert part.status_code == 206 and part.content == b"fLaC"
            for path in (detail, detail + "/score", audio + "?download=true"):
                assert (await visitor.get(path)).status_code == 404
            (await artist.delete(detail)).raise_for_status()
            assert (await admin.get("/api/state")).json()["history"] == []
            for path in (detail, detail + "/score", audio):
                assert (await admin.get(path)).status_code == 404


async def test_offline_or_changed_engine_keeps_draft(tmp_path):
    calls = []

    def offline(req):
        calls.append(req.url.path)
        return httpx.Response(503)

    async with panel(tmp_path, offline) as (app, client):
        draft = app.state.store.for_user("admin").create_draft("песня", BRIEF)
        path = f"/api/drafts/{draft['id']}/approve"
        assert (await client.post(path, json={"brief": BRIEF, "expected_engine": "ace_step"})).status_code == 409
        assert (await client.post(path, json={"brief": BRIEF, "expected_engine": "yue2"})).status_code == 503
        state = (await client.get("/api/state")).json()
        assert len(state["drafts"]) == 1 and not state["jobs"] and calls == ["/health"]


async def test_cached_online_state_is_rechecked_before_approval(tmp_path):
    online = True
    posted = []

    def service(req):
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"}) if online else httpx.Response(503)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "yue2"}]})
        posted.append(req.url.path)
        return httpx.Response(500)

    async with panel(tmp_path, service) as (app, client):
        assert await app.state.health.generation_available()
        draft = app.state.store.for_user("admin").create_draft("песня", BRIEF)
        online = False
        path = f"/api/drafts/{draft['id']}/approve"
        assert (await client.post(path, json={"brief": BRIEF, "expected_engine": "yue2"})).status_code == 503
        assert not posted and app.state.store.for_user("admin").draft(draft["id"])


async def test_changed_draft_cannot_render_with_old_score(tmp_path):
    plans = []

    def service(req):
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "yue2"}]})
        plans.append(json.loads(req.content)["request"]["options"])
        return httpx.Response(200, json={"artifacts": {"id": "score", "payload": base64.b64encode(SCORE.encode()).decode()}})

    async with panel(tmp_path, service) as (app, client):
        legacy = {**BRIEF, "lyrics": "Первая строка\r\nВторая строка"}
        draft = app.state.store.for_user("admin").create_draft("песня", legacy)
        path = "/api/drafts/" + draft["id"]
        payload = {"brief": draft["brief"], "expected_engine": "yue2"}
        score = (await client.post(path + "/score", json=payload)).raise_for_status().json()
        stale_engine = {**payload, "expected_engine": "ace_step"}
        assert (await client.post(path + "/score", json=stale_engine)).status_code == 409
        assert (await client.post(path + "/score", json=payload)).json()["id"] == score["id"]
        new_brief = {**draft["brief"], "lyrics": "Песня с другими словами"}
        changed = (await client.put(path, json={"brief": new_brief})).raise_for_status().json()
        assert changed["score"] is None
        render = {**payload, "brief": new_brief, "score": {"id": score["id"], "tempo": 125}}
        assert (await client.post(path + "/approve", json=render)).status_code == 409
        assert len(plans) == 1 and plans[0]["stop_after"] == "abc"
