"""The paid task and its subsequent file download use different credentials and retry rules."""

import json
import logging
from uuid import uuid4

import httpx
import pytest

from app.clients.runware import DownloadPending, Runware, RunwareError, download_flac, logger
from app.runware_brief import runware_task
from tests.test_queue import BRIEF


MODEL = "runware:ace-step@v1.5-xl-turbo"
ENDPOINT = "https://api.runware.ai/v1"
AUDIO = "https://am.runware.ai/audio/song.flac?signature=private-test"


@pytest.fixture
def cloud_log(monkeypatch, caplog):
    monkeypatch.setattr(logger, "handlers", [caplog.handler])
    monkeypatch.setattr(logger, "propagate", False)
    caplog.set_level(logging.WARNING, logger=logger.name)
    return caplog


async def test_runware_posts_one_task_with_no_redirects_and_parses_reply():
    requested = runware_task(BRIEF, MODEL)
    task_id = requested[0]["taskUUID"]
    audio_id = str(uuid4())
    calls = []

    def respond(request):
        calls.append(request)
        return httpx.Response(200, json={"data": [{"taskUUID": task_id, "audioUUID": audio_id,
                                                   "seed": 0, "cost": 0, "audioURL": AUDIO}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        cloud = Runware(http, ENDPOINT, "local-test-key", MODEL)
        await cloud.health()
        assert calls == []
        result = await cloud.generate(requested)
    request, = calls
    assert request.method == "POST" and str(request.url) == ENDPOINT
    assert request.headers["Authorization"] == "Bearer local-test-key"
    assert request.headers["Content-Type"] == "application/json; charset=utf-8"
    assert json.loads(request.content) == requested
    assert request.extensions["runware"] and request.extensions["timeout"]["read"] == 150
    assert result.url == AUDIO
    assert result.metadata == {"taskUUID": task_id, "audioUUID": audio_id, "seed": 0, "cost": 0}


async def test_errors_show_provider_message_and_redact_logs_and_urls(cloud_log):
    task = runware_task({**BRIEF, "style": "Медленная ночная босанова"}, MODEL)
    key = "test-runware-key"
    message = f"Invalid duration or unavailable file {AUDIO} (Bearer {key})"
    echoed = {"positivePrompt": "Сокращённый стиль", "lyrics": "Один куплет",
              "nested": [{"api_key": "unknown-key", "audioURL": AUDIO, "accessToken": "unknown-token"}]}
    error = {"errors": [{"message": message}], "echo": [task, echoed]}
    raw = json.dumps(error, ensure_ascii=True).encode("ascii")
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(422, content=raw))) as http:
        with pytest.raises(RunwareError, match="Invalid duration") as failure:
            await Runware(http, ENDPOINT, key, MODEL).generate(task)
    assert "422" in cloud_log.text and "Invalid duration" in cloud_log.text
    for private in (key, AUDIO, "private-test", task[0]["positivePrompt"], "Кот уже проснулся", "Один куплет",
                    "Сокращённый стиль", "unknown-key", "unknown-token", r"\u04"):
        assert private not in str(failure.value) and private not in cloud_log.text


async def test_malformed_error_body_never_reaches_diagnostics(cloud_log):
    task = runware_task(BRIEF, MODEL)
    raw = b'{"errors":[{"secret":"not-in-log"'
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(502, content=raw))) as http:
        with pytest.raises(RunwareError, match="502") as failure:
            await Runware(http, ENDPOINT, "fake", MODEL).generate(task)
    assert "502" in cloud_log.text and "not-in-log" not in str(failure.value) + cloud_log.text


@pytest.mark.parametrize("reply", ["processing", "other-task", "invalid-url", "invalid-body", "redirect"])
async def test_runware_rejects_nonfinal_mismatched_and_invalid_responses(reply):
    task = runware_task(BRIEF, MODEL)
    count = 0

    def respond(req):
        nonlocal count
        count += 1
        entry = {"audioUUID": str(uuid4()), "taskUUID": task[0]["taskUUID"], "audioURL": AUDIO}
        if reply == "processing":
            return httpx.Response(200, json={"data": [{"taskUUID": entry["taskUUID"], "status": "processing"}]})
        if reply == "other-task":
            entry["taskUUID"] = str(uuid4())
        if reply == "invalid-url":
            entry["audioURL"] = "https://example.invalid/unrelated.flac"
        if reply == "invalid-body":
            return httpx.Response(200, content=b"down")
        if reply == "redirect":
            return httpx.Response(307, headers={"location": "https://example.invalid/another"})
        return httpx.Response(200, json={"data": [entry]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), follow_redirects=True) as http:
        with pytest.raises(RunwareError):
            await Runware(http, ENDPOINT, "fake", MODEL).generate(task)
    assert count == 1


async def test_download_rejects_a_redirect_and_invalid_audio(tmp_path):
    responses = [httpx.Response(307, headers={"location": "https://example.invalid/other.flac"}),
                 httpx.Response(200, content=b"not a FLAC")]
    destination = tmp_path / "song.flac"
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: responses.pop(0)), follow_redirects=True) as http:
        for error, reason in ((RunwareError, "307"), (DownloadPending, "FLAC")):
            with pytest.raises(error, match=reason):
                await download_flac(http, AUDIO, destination, 30)
            assert not list(tmp_path.iterdir())
