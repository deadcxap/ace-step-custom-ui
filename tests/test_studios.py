import asyncio
import io
import shutil
import wave

import httpx
import pytest

from app.config import Settings
from app.main import create_app


@pytest.fixture
async def two_studios(tmp_path, upstream):
    config = Settings(tmp_path, "http://ace.test", "ace-test", "router-test",
                      "example/songwriter", "owner", "owner-pass")
    app = create_app(config, transport=upstream.transport(), poll_interval=0.01)
    transport = httpx.ASGITransport(app=app)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=transport, base_url="http://panel.test") as owner,
        httpx.AsyncClient(transport=transport, base_url="http://panel.test") as operator,
    ):
        assert (await owner.post("/login", data={"username": "owner", "password": "owner-pass"})).status_code == 303
        credentials = {"username": "artist", "password": "artist-pass"}
        created = await owner.post("/api/admin/users", json=credentials)
        assert created.status_code == 201
        assert (await operator.post("/login", data=credentials)).status_code == 303
        owner.headers["X-Studio-Id"] = "admin"
        operator.headers["X-Studio-Id"] = created.json()["id"]
        yield owner, operator


async def make_draft(client, request):
    response = await client.post("/api/drafts", json={"request": request})
    assert response.status_code == 201, response.text
    return response.json()


async def wait_for_job(client, job_id, status):
    async with asyncio.timeout(10):
        while True:
            jobs = (await client.get("/api/state")).json()["jobs"]
            if any(job["id"] == job_id and job["status"] == status for job in jobs):
                return jobs
            await asyncio.sleep(0.01)


async def test_drafts_and_playback_are_private_in_both_directions(two_studios, upstream):
    owner, operator = two_studios
    for client, other, request in [(owner, operator, "Первая сцена"), (operator, owner, "Вторая сцена")]:
        draft = await make_draft(client, request)
        path = "/api/drafts/" + draft["id"]
        edit = {"brief": draft["brief"]}
        generated = upstream.drafts
        assert (await other.put(path, json=edit)).status_code == 404
        assert (await other.post(path + "/regenerate")).status_code == 404
        assert (await other.post(path + "/approve", json=edit)).status_code == 404
        assert (await other.delete(path)).is_success
        assert upstream.drafts == generated and not upstream.submissions
        studio_drafts = (await client.get("/api/state")).json()["drafts"]
        assert [(item["id"], item["brief"]) for item in studio_drafts] == [(draft["id"], draft["brief"])]
        other_state = await other.get("/api/state")
        assert draft["id"] not in other_state.text and request not in other_state.text

    preferences = {"autoplay": True, "sound": "bell"}
    assert (await owner.put("/api/settings", json=preferences)).is_success
    assert (await operator.get("/api/state")).json()["settings"] == {"autoplay": False, "sound": "chime"}

    # A previously open owner tab now sends requests using the artist's session cookie.
    previous = operator.headers["X-Studio-Id"]
    operator.headers["X-Studio-Id"] = "admin"
    result = await operator.delete("/api/drafts/" + draft["id"])
    assert result.status_code == 409 and result.headers["X-Studio-Changed"] == "1"
    operator.headers["X-Studio-Id"] = previous
    assert [item["id"] for item in (await operator.get("/api/state")).json()["drafts"]] == [draft["id"]]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the generated audio")
async def test_admin_reads_all_history_but_each_studio_controls_only_its_jobs(two_studios, upstream):
    owner, operator = two_studios
    upstream.held_tasks.add(1)
    first = await make_draft(owner, "Песня владельца")
    second = await make_draft(operator, "Песня артиста")
    for client, draft in [(owner, first), (operator, second)]:
        path = f"/api/drafts/{draft['id']}/approve"
        assert (await client.post(path, json={"brief": draft["brief"]})).is_success

    assert len(await wait_for_job(owner, first["id"], "running")) == 1
    assert len(await wait_for_job(operator, second["id"], "queued")) == 1
    assert len(upstream.submissions) == 1
    state = (await owner.get("/api/state")).json()
    assert [(row["id"], row["owner_name"], row["is_own"], row["status"]) for row in state["history"]] == [
        (first["id"], "owner", True, "running"), (second["id"], "artist", False, "queued")]
    assert "history" not in (await operator.get("/api/state")).json()
    assert (await owner.delete("/api/queue/" + second["id"])).status_code == 400
    assert (await owner.get("/api/history/" + second["id"])).json()["brief"]["lyrics"] == second["brief"]["lyrics"]
    assert (await owner.get("/api/audio/" + second["id"])).status_code == 404

    extra = await make_draft(operator, "Передумал, отменяю")
    assert (await operator.post(f"/api/drafts/{extra['id']}/approve", json={"brief": extra["brief"]})).is_success
    assert (await operator.delete("/api/queue/" + extra["id"])).is_success
    assert (await operator.get("/api/history/" + extra["id"])).status_code == 404
    assert (await owner.get("/api/history/" + extra["id"])).status_code == 404

    upstream.held_tasks.remove(1)
    assert len(await wait_for_job(owner, first["id"], "ready")) == 1
    assert len(await wait_for_job(operator, second["id"], "ready")) == 1
    assert len(upstream.submissions) == 2
    history = (await owner.get("/api/state")).json()["history"]
    assert [(row["id"], row["deletable"]) for row in history] == [(first["id"], True), (second["id"], False)]

    for client, other, track in [(owner, operator, first), (operator, owner, second)]:
        history = "/api/history/" + track["id"]
        audio = "/api/audio/" + track["id"]
        if other is owner:
            assert (await other.get(history)).json()["payload"]["lyrics"] == track["brief"]["lyrics"]
            part = await other.get(audio, headers={"Range": "bytes=0-63"})
            assert part.status_code == 206 and len(part.content) == 64
            download = await other.get(audio + "?download=true")
            assert download.is_success and "attachment" in download.headers["content-disposition"]
        else:
            assert (await other.get(history)).status_code == 404
            assert (await other.get(audio, headers={"Range": "bytes=0-63"})).status_code == 404
            assert (await other.get(audio + "?download=true")).status_code == 404
        assert (await other.post(history + "/variant")).status_code == 404
        assert (await other.delete(history)).status_code == 400
        assert (await client.get(audio, headers={"Range": "bytes=0-63"})).status_code == 206
        assert (await client.get(history)).json()["payload"]["lyrics"] == track["brief"]["lyrics"]
        variant = await client.post(history + "/variant")
        assert variant.status_code == 201 and variant.json()["request"] == track["request"]
        assert variant.json()["id"] not in (await other.get("/api/state")).text

    assert (await owner.delete("/api/history")).is_success
    assert (await owner.get("/api/audio/" + first["id"])).status_code == 404
    assert (await operator.get("/api/audio/" + second["id"])).is_success
    assert [row["id"] for row in (await owner.get("/api/state")).json()["history"]] == [second["id"]]
    assert [job["id"] for job in (await operator.get("/api/state")).json()["jobs"]] == [second["id"]]


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required to save a reference")
async def test_reference_presets_preview_crop_and_attachment_are_private(two_studios, tmp_path):
    owner, operator = two_studios
    raw = io.BytesIO()
    with wave.open(raw, "wb") as track:
        track.setparams((1, 2, 48000, 0, "NONE", ""))
        track.writeframes(b"\0\0" * 48000)
    presets = []
    for client, other, name in [(owner, operator, "Ритм владельца"), (operator, owner, "Ритм артиста")]:
        saved = await client.post("/api/references", files={"file": ("drums.wav", raw.getvalue(), "audio/wav")},
                                  data={"start": 0, "end": 1, "name": name})
        assert saved.status_code == 201
        key = saved.json()["id"]
        presets.append((client, other, key, name))
        preview = f"/api/references/{key}/audio"
        assert (await client.get(preview)).status_code == 200
        assert (await other.get(preview)).status_code == 404
        assert saved.json() in (await client.get("/api/state")).json()["presets"]
        assert key not in (await other.get("/api/state")).text
        cropped = await other.post("/api/references", data={"source_id": key, "start": 0, "end": 0.5})
        assert cropped.status_code == 400
        draft = await make_draft(other, "Хочу записать барабаны")
        edit = {"brief": draft["brief"], "reference_id": key}
        path = "/api/drafts/" + draft["id"]
        assert (await other.put(path, json=edit)).status_code == 404
        assert (await other.post(path + "/approve", json=edit)).status_code == 404
        state = (await other.get("/api/state")).json()
        assert next(item for item in state["drafts"] if item["id"] == draft["id"])["reference_id"] is None
        assert state["jobs"] == []

    for client, other, key, name in presets:
        draft = await make_draft(client, "Песня с пресетом")
        approved = {"brief": draft["brief"], "reference_id": key}
        (await client.post(f"/api/drafts/{draft['id']}/approve", json=approved)).raise_for_status()
        # History survives subsequent changes to the studio's preset library.
        owner_id = client.headers["X-Studio-Id"]
        directory = tmp_path if owner_id == "admin" else tmp_path / "studios" / owner_id
        (directory / "references" / key / "name.txt").unlink()
        history = "/api/history/" + draft["id"]
        detail = (await client.get(history)).raise_for_status().json()
        assert detail["has_reference"] and detail["reference_name"] == name
        if other is owner:
            assert (await other.get(history)).json()["reference_name"] == name
        else:
            assert (await other.get(history)).status_code == 404


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the generated audio")
async def test_deleting_a_user_finishes_started_job_and_withdraws_waiting_work(two_studios, upstream):
    owner, operator = two_studios
    upstream.held_tasks.add(1)
    for client, text in [(operator, "Уже играет"), (operator, "Ожидает"), (owner, "Следующая студия")]:
        song = await make_draft(client, text)
        assert (await client.post(f"/api/drafts/{song['id']}/approve", json={"brief": song["brief"]})).is_success
    assert len(upstream.submissions) == 1
    assert (await owner.delete("/api/admin/users/" + operator.headers["X-Studio-Id"])).is_success
    assert (await operator.get("/api/state")).status_code == 401
    upstream.held_tasks.clear()
    await wait_for_job(owner, song["id"], "ready")
    assert len(upstream.submissions) == 2
    history = (await owner.get("/api/state")).json()["history"]
    assert [(job["request"], job["status"], job["is_own"]) for job in history] == [
        ("Уже играет", "ready", False), ("Ожидает", "failed", False), ("Следующая студия", "ready", True)]
    assert history[0]["owner_name"] == history[1]["owner_name"] == "Удалённый пользователь"
    credentials = {"username": "artist", "password": "artist-new-pass"}
    account = (await owner.post("/api/admin/users", json=credentials)).raise_for_status().json()
    assert (await operator.post("/login", data=credentials)).status_code == 303
    operator.headers["X-Studio-Id"] = account["id"]
    assert (await operator.get("/api/state")).json()["jobs"] == []
    assert (await operator.get("/api/history/" + history[0]["id"])).status_code == 404
    assert (await operator.get("/api/audio/" + history[0]["id"])).status_code == 404
