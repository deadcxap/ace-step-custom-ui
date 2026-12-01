"""Verify the writer and lyric reviewer reach OpenRouter with independent settings."""

import json
from contextlib import asynccontextmanager

import httpx
import pytest

from app.config import Settings
from app.main import create_app
from app.runtime_settings import DEFAULTS
from tests.test_lyric_review_flow import wait_review
from tests.test_studios import make_draft


MODEL = "OPENROUTER_REVIEW_MODEL"
EFFORT = "OPENROUTER_REVIEW_REASONING_EFFORT"
ADMIN = "/api/admin/settings"


@pytest.fixture
def completions(tmp_path, upstream, monkeypatch):
    for key, value in {
        "DATA_DIR": str(tmp_path), "ADMIN_USERNAME": "admin", "ADMIN_PASSWORD": "test-password",
        "ACE_API_URL": "", "ACE_API_KEY": "", "OPENROUTER_API_KEY": "test-key",
        "OPENROUTER_MODEL": "example/writer", "OPENROUTER_REASONING_EFFORT": "high",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv(MODEL, raising=False)
    monkeypatch.delenv(EFFORT, raising=False)
    sent = []
    handle = upstream.handle

    def record(request):
        if request.url.path == "/api/v1/models/example/unavailable/endpoints":
            return httpx.Response(404)
        if request.url.path == "/api/v1/models/example/split-support/endpoints":
            endpoints = [{"supported_parameters": ["structured_outputs"]}, {"supported_parameters": ["reasoning"]}]
            return httpx.Response(200, json={"data": {"endpoints": endpoints}})
        if request.url.path == "/api/v1/models/example/structured-only/endpoints":
            return httpx.Response(200, json={"data": {"endpoints": [{"supported_parameters": ["structured_outputs"]}]}})
        if request.url.path == "/api/v1/chat/completions":
            assert request.headers["Authorization"] == "Bearer test-key"
            body = json.loads(request.content)
            effort = body["reasoning"]["effort"] if "reasoning" in body else None
            sent.append((body["response_format"]["json_schema"]["name"], body["model"], effort))
        return handle(request)

    monkeypatch.setattr(upstream, "handle", record)
    return sent


@asynccontextmanager
async def open_panel(upstream):
    app = create_app(Settings.from_env(), transport=upstream.transport())
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://panel.test") as client,
    ):
        response = await client.post("/login", data={"username": "admin", "password": "test-password"})
        assert response.status_code == 303
        yield client


async def review_again(client, draft):
    response = await client.post(f"/api/drafts/{draft['id']}/review", json={"lyrics": draft["brief"]["lyrics"]})
    assert response.raise_for_status().json()["status"] == "clean"


async def test_container_review_settings_admin_overrides_restart_and_reset(upstream, completions, monkeypatch):
    monkeypatch.setenv(MODEL, "example/checker")
    monkeypatch.setenv(EFFORT, "minimal")
    async with open_panel(upstream) as client:
        fields = (await client.get(ADMIN)).raise_for_status().json()["fields"]
        assert fields[MODEL] == fields[EFFORT] == {"source": "external", "value": None}
        draft = await make_draft(client, "Проверка настроек")
        await wait_review(client, draft["id"], "clean")
        assert completions == [("song_brief", "example/writer", "high"), ("lyric_review", "example/checker", "minimal")]
        changes = {MODEL: "example/alternative", EFFORT: "medium"}
        (await client.patch(ADMIN, json={"changes": changes})).raise_for_status()
        await review_again(client, draft)
        assert completions[-1] == ("lyric_review", "example/alternative", "medium")

    async with open_panel(upstream) as client:
        fields = (await client.get(ADMIN)).raise_for_status().json()["fields"]
        for key, value in changes.items():
            assert fields[key] == {"source": "override", "value": value}
        await review_again(client, draft)
        assert completions[-1] == ("lyric_review", "example/alternative", "medium")
        (await client.patch(ADMIN, json={"changes": {MODEL: None}})).raise_for_status()
        await review_again(client, draft)
        assert completions[-1] == ("lyric_review", "example/checker", "medium")
        (await client.patch(ADMIN, json={"changes": {EFFORT: None}})).raise_for_status()
        await review_again(client, draft)
        assert completions[-1] == ("lyric_review", "example/checker", "minimal")


async def test_review_defaults_are_independent_of_writer_settings_and_reset_per_field(upstream, completions):
    checker, effort = DEFAULTS[MODEL], DEFAULTS[EFFORT]
    async with open_panel(upstream) as client:
        initial = (await client.get(ADMIN)).raise_for_status().json()["fields"]
        assert initial[MODEL] == {"source": "default", "value": checker}
        assert initial[EFFORT] == {"source": "default", "value": effort}
        draft = await make_draft(client, "Песня без отдельных настроек проверки")
        await wait_review(client, draft["id"], "clean")
        assert completions == [("song_brief", "example/writer", "high"), ("lyric_review", checker, effort)]
        changes = {EFFORT: "high", "OPENROUTER_MODEL": "example/new", "OPENROUTER_REASONING_EFFORT": "medium"}
        (await client.patch(ADMIN, json={"changes": changes})).raise_for_status()
        await review_again(client, draft)
        assert completions[-1] == ("lyric_review", checker, "high")
        changes = {MODEL: "example/checker", EFFORT: None}
        (await client.patch(ADMIN, json={"changes": changes})).raise_for_status()
        new_draft = await make_draft(client, "Второй текст")
        await wait_review(client, new_draft["id"], "clean")
        assert completions[-2:] == [("song_brief", "example/new", "medium"), ("lyric_review", "example/checker", effort)]
        fields = (await client.patch(ADMIN, json={"changes": {MODEL: None}})).raise_for_status().json()["fields"]
        assert fields[MODEL] == initial[MODEL] and fields[EFFORT] == initial[EFFORT]
        await review_again(client, new_draft)
        assert completions[-1] == ("lyric_review", checker, effort)


async def test_none_effort_uses_the_reasoning_parameter_only_when_the_review_route_supports_it(
        upstream, completions, monkeypatch):
    monkeypatch.setenv(MODEL, "example/structured-only")
    monkeypatch.setenv(EFFORT, "none")
    async with open_panel(upstream) as client:
        draft = await make_draft(client, "Проверка без рассуждения")
        await wait_review(client, draft["id"], "clean")
        assert completions == [("song_brief", "example/writer", "high"), ("lyric_review", "example/structured-only", None)]

        (await client.patch(ADMIN, json={"changes": {EFFORT: "low"}})).raise_for_status()
        response = await client.post(f"/api/drafts/{draft['id']}/review", json={"lyrics": draft["brief"]["lyrics"]})
        assert response.raise_for_status().json()["status"] == "error"
        assert len(completions) == 2

        changes = {MODEL: "example/reasoning-capable", EFFORT: "none"}
        (await client.patch(ADMIN, json={"changes": changes})).raise_for_status()
        await review_again(client, draft)
        assert completions[-1] == ("lyric_review", "example/reasoning-capable", "none")


@pytest.mark.parametrize(("field", "configured"), [
    (MODEL, "example/unavailable"), (MODEL, "mistyped-model"),
    (MODEL, "example/split-support"), (EFFORT, "mistyped-effort"),
])
async def test_bad_review_config_keeps_writer_usable_and_avoids_expensive_fallback(
        upstream, completions, monkeypatch, field, configured):
    monkeypatch.setenv(field, configured)
    if configured == "example/split-support":
        monkeypatch.setenv(EFFORT, "low")
    async with open_panel(upstream) as client:
        draft = await make_draft(client, "Работающий черновик")
        failed = await wait_review(client, draft["id"], "error")
        assert failed["review"]["findings"] == []
        assert completions == [("song_brief", "example/writer", "high")]
        assert (await client.get("/api/state")).json()["model_error"] is None
        (await client.patch(ADMIN, json={"changes": {MODEL: "example/working", EFFORT: "low"}})).raise_for_status()
        await review_again(client, draft)
        assert completions[-1] == ("lyric_review", "example/working", "low")
        (await client.patch(ADMIN, json={"changes": {field: None}})).raise_for_status()
        response = await client.post(f"/api/drafts/{draft['id']}/review", json={"lyrics": draft["brief"]["lyrics"]})
        assert response.raise_for_status().json()["status"] == "error"
        assert len(completions) == 2
