import asyncio
import io
import os
import shutil
import sqlite3
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.fakes import FakeServices


def panel(directory, upstream):
    config = Settings(directory, "http://generator.test", "ace-test-token", "router-test-token",
                      "example/songwriter", "streamer", "test-password")
    return TestClient(create_app(config, transport=upstream.transport(), poll_interval=0.02),
                      follow_redirects=False)


def login(client):
    response = client.post("/login", data={"username": "streamer", "password": "test-password"})
    assert response.status_code == 303
    assert "httponly" in response.headers["set-cookie"].lower()


def draft(client, text):
    response = client.post("/api/drafts", json={"request": text})
    assert response.status_code == 201, response.text
    return response.json()


def jobs_matching(client, condition):
    deadline = time.monotonic() + 6
    while time.monotonic() < deadline:
        jobs = client.get("/api/state").json()["jobs"]
        if condition(jobs):
            return jobs
        time.sleep(0.01)
    pytest.fail(f"Queue did not reach expected state: {jobs}")


@pytest.mark.parametrize(("name", "mode", "code"), [
    ("panel.sqlite3", "rw", sqlite3.SQLITE_CANTOPEN),
    ("queue.sqlite3", "ro", sqlite3.SQLITE_READONLY),
])
def test_startup_reports_unwritable_storage(tmp_path, monkeypatch, name, mode, code):
    database = tmp_path / name
    if mode == "ro":
        database.touch()
    connect = sqlite3.connect

    def restricted_connect(path, **kwargs):
        if path == database:
            # Exercise SQLite open/write errors even when the tests run as root.
            return connect(f"{database.as_uri()}?mode={mode}", uri=True, **kwargs)
        return connect(path, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", restricted_connect)
    with pytest.raises(sqlite3.OperationalError) as failure, panel(tmp_path, FakeServices()):
        pass
    assert failure.value.sqlite_errorcode & 0xff == code
    assert f"DATA_DIR={tmp_path}" in failure.value.__notes__[0]
    assert f"UID {os.geteuid()}" in failure.value.__notes__[0]


def test_corrupt_database_is_preserved_and_reported_as_corrupt(tmp_path):
    database = tmp_path / "panel.sqlite3"
    contents = b"This file is not a SQLite database."
    database.write_bytes(contents)
    with pytest.raises(sqlite3.DatabaseError) as failure, panel(tmp_path, FakeServices()):
        pass
    assert failure.value.sqlite_errorcode == sqlite3.SQLITE_NOTADB
    assert not getattr(failure.value, "__notes__", [])
    assert database.read_bytes() == contents


def test_model_recovery_draft_lifecycle_and_access(tmp_path):
    upstream = FakeServices()
    upstream.supported = False
    with panel(tmp_path, upstream) as client:
        assert client.get("/").headers["location"] == "/login"
        assert client.get("/api/state").status_code == 401
        assert client.get("/api/audio/any").status_code == 401
        assert client.post("/login", data={"username": "streamer", "password": "wrong"}).status_code == 401
        login(client)
        state = client.get("/api/state").json()
        assert "структурированных" in state["model_error"]
        assert client.post("/api/drafts", json={"request": "Песня"}).status_code == 400
        upstream.supported = True
        upstream.reject = True
        rejected = client.post("/api/drafts", json={"request": "Отклоняемая заявка"})
        assert rejected.status_code == 400 and "отклонён" in rejected.json()["detail"]
        assert not client.get("/api/state").json()["drafts"]
        upstream.reject = False
        song = draft(client, "Русская песня")
        route = "/api/drafts/" + song["id"]
        assert song["brief"]["language"] == "ru"
        edited = {**song["brief"], "lyrics": "[Verse]\nДругой куплет"}
        assert client.put(route, json={"brief": edited}).json()["brief"] == edited
        refreshed = client.post(route + "/regenerate").json()
        assert refreshed["id"] == song["id"] and refreshed["brief"]["lyrics"] != edited["lyrics"]
        assert client.get("/api/state").json()["model_error"] is None
        assert client.delete(route).is_success
        assert not upstream.submissions and upstream.drafts == 3
        update = {"sound": "off", "autoplay": True}
        assert client.put("/api/settings", json=update, headers={"Origin": "https://other.example"}).status_code == 403
        assert client.get("/api/state").json()["settings"] == {"sound": "chime", "autoplay": False}
        assert client.put("/api/settings", json=update).is_success
        for path in ("/", "/api/state"):
            page = client.get(path)
            assert page.is_success
            for secret in ("ace-test-token", "router-test-token", "test-password", "generator.test"):
                assert secret not in page.text
        token = client.cookies.get("ace_session")
        assert client.post("/logout").status_code == 303
        client.cookies.set("ace_session", token)
        assert client.get("/api/state").status_code == 401

    with panel(tmp_path, upstream) as restarted:
        login(restarted)
        state = restarted.get("/api/state").json()
        assert state["settings"] == {"sound": "off", "autoplay": True}
        assert state["drafts"] == [] and state["jobs"] == []


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the HTTP audio flow")
def test_approval_freezes_clip_fifo_and_history(tmp_path):
    upstream = FakeServices()
    upstream.held_tasks = {1, 2}
    with panel(tmp_path, upstream) as client:
        login(client)
        first = draft(client, "Первая песня")
        second = draft(client, "Вторая песня")

        raw = io.BytesIO()
        with wave.open(raw, "wb") as audio:
            audio.setparams((1, 2, 48000, 0, "NONE", ""))
            audio.writeframes(b"\0\0" * 24000 + b"\x28\x01" * 24000)
        saved = client.post("/api/references", files={"file": ("ref.wav", raw.getvalue(), "audio/wav")},
                            data={"start": 0.5, "end": 1.0, "name": "Пресет"})
        assert saved.status_code == 201
        clip_id = saved.json()["id"]
        reference = client.get(f"/api/references/{clip_id}/audio").content
        with wave.open(io.BytesIO(reference), "rb") as audio:
            assert audio.getnframes() == 24000 and any(audio.readframes(5))

        url = f"/api/drafts/{first['id']}/approve"
        edit = {"brief": {**first["brief"], "bpm": 160, "time": "6", "duration": 210}, "reference_id": clip_id}
        assert not upstream.submissions
        assert client.post(url, json=edit).is_success
        assert client.post(url, json=edit).is_success
        assert client.post(f"/api/drafts/{second['id']}/approve", json={"brief": second["brief"]}).is_success
        jobs = jobs_matching(client, lambda jobs: len(jobs) == 2 and jobs[0]["progress"] is not None)
        assert jobs[0]["status"] == "running" and jobs[1]["status"] == "queued" and jobs[1]["position"] == 1
        assert jobs[0]["stage"] in {"Подготавливаем музыкальные параметры", "Создаём аудиокоды",
                                     "Генерируем музыку", "Декодируем аудио", "Подготавливаем файл"}
        assert len(upstream.submissions) == 1
        submitted = upstream.submissions[0]
        assert submitted["reference_audio"] == reference
        assert submitted["bpm"] == "160" and submitted["time_signature"] == "6"
        assert submitted["audio_duration"] == "210"
        assert client.delete(f"/api/history/{first['id']}").status_code == 400
        upstream.held_tasks.remove(1)
        jobs_matching(client, lambda jobs: jobs[0]["status"] == "ready" and jobs[1]["status"] == "running")
        media = f"/api/audio/{first['id']}"
        full = client.get(media + "?download=true")
        assert full.status_code == 200 and full.headers["content-type"].startswith("audio/mpeg")
        assert "attachment" in full.headers["content-disposition"]
        part = client.get(media, headers={"Range": "bytes=0-63"})
        assert part.status_code == 206 and part.content == full.content[:64]
        assert client.delete("/api/history").is_success
        assert client.get(media).status_code == 404 and not list(tmp_path.rglob("*.mp3"))
        jobs = client.get("/api/state").json()["jobs"]
        assert len(jobs) == 1 and jobs[0]["id"] == second["id"]
        upstream.held_tasks.remove(2)
        jobs_matching(client, lambda jobs: len(jobs) == 1 and jobs[0]["status"] == "ready")
        assert len(upstream.submissions) == 2
        assert "audio_duration" not in upstream.submissions[1]
        assert client.get("/api/state").json()["drafts"] == []

    with panel(tmp_path, upstream) as restarted:
        media = f"/api/audio/{second['id']}"
        assert restarted.get(media, headers={"Range": "bytes=0-63"}).status_code == 401
        login(restarted)
        assert restarted.get(media).is_success
        assert restarted.delete(f"/api/history/{second['id']}").is_success
        assert restarted.get(media).status_code == 404
        assert not list(tmp_path.rglob("*.mp3"))


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the HTTP audio flow")
def test_clearing_history_during_a_range_download(tmp_path, monkeypatch):
    with panel(tmp_path, FakeServices()) as client:
        login(client)
        song = draft(client, "Песня на память")
        key = song["id"]
        assert client.post(f"/api/drafts/{key}/approve", json={"brief": song["brief"]}).is_success
        jobs_matching(client, lambda jobs: jobs and jobs[0]["status"] == "ready")
        url = f"/api/audio/{key}"
        expected = client.get(url).content[:64]

        # Pause the transfer after the server has committed to its range response.
        headers_sent = threading.Event()
        resume = threading.Event()
        serve_file = FileResponse.__call__

        async def pause_after_headers(response, scope, receive, send):
            async def paused_send(message):
                await send(message)
                if message["type"] == "http.response.start":
                    headers_sent.set()
                    assert await asyncio.to_thread(resume.wait, 5)

            await serve_file(response, scope, receive, paused_send)

        monkeypatch.setattr(FileResponse, "__call__", pause_after_headers)
        with ThreadPoolExecutor(max_workers=1) as reader:
            download = reader.submit(client.get, url + "?download=true", headers={"Range": "bytes=0-63"})
            try:
                assert headers_sent.wait(5)
                assert client.delete("/api/history").is_success
                assert not list(tmp_path.rglob("*.mp3"))
                assert client.get(url).status_code == 404
            finally:
                resume.set()
            partial = download.result(timeout=5)
        assert partial.status_code == 206 and partial.content == expected
        assert "attachment" in partial.headers["content-disposition"]
