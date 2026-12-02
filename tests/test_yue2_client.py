import base64
import io
import json
import shutil
import wave

import httpx
import pytest
from mutagen.flac import FLAC

from app.clients import yue2
from app.clients.yue2 import Yue2, YueError, YueOffline, YueUncertain


BRIEF = {"style": "synth pop", "lyrics": "[Verse]\nПесня кота", "bpm": 85, "duration": 60, "time": "3"}
SCORE = "X:1\nM:6/8\nQ:1/4=90\nK:C\n"


def encoded_artifact():
    return {"id": "score", "kind": "custom", "payload": base64.b64encode(SCORE.encode()).decode()}


async def test_contract_uses_only_active_model_and_no_credentials():
    calls = []

    def server(req):
        calls.append(req.url.path)
        assert "authorization" not in req.headers
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "yue2"}]})
        assert req.method == "POST" and req.url.path == "/v1/tasks/run"
        payload = json.loads(req.content)
        request = payload["request"]
        assert set(payload) == {"model", "request"} and payload["model"] == "yue2"
        assert set(request) == {"options", "seed", "lyrics"} and request["lyrics"] == BRIEF["lyrics"]
        assert 0 <= request["seed"] < 2**31
        assert request["options"] == {"cot": "full", "guidance_scale": 1.01, "num_inference_steps": 16,
                                      "style": "synth pop, slow tempo", "stop_after": "abc"}
        return httpx.Response(200, json={"artifacts": [encoded_artifact()]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
        client = Yue2(http, "http://yue.test/", guidance=1.01, steps=16)
        await client.health()
        assert await client.plan(BRIEF) == SCORE
        request = client.payload({**BRIEF, "bpm": 155}, abc=SCORE, seed=123)["request"]
        assert request["options"]["abc"] == SCORE and request["seed"] == 123
        assert request["options"]["style"].endswith("fast tempo")
        with pytest.raises(YueError, match="вокальный"):
            client.payload({**BRIEF, "instrumental": True})
    assert calls == ["/health", "/v1/models", "/v1/tasks/run"]


@pytest.mark.parametrize(("artifacts", "supplied_score", "expected"), [
    (encoded_artifact(), None, SCORE), ([encoded_artifact()], None, SCORE),
    (None, SCORE + "% approved edit\n", SCORE + "% approved edit\n"),
    ([encoded_artifact()], "% original input\n", SCORE),
])
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for local transcoding")
async def test_disk_response_transcodes_and_recovers_without_resubmitting(tmp_path, artifacts, supplied_score, expected,
                                                                           monkeypatch):
    source = io.BytesIO()
    with wave.open(source, "wb") as writer:
        writer.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        writer.writeframes(b"\xff\xff\xfe\xff" * 12000)
    audio = base64.b64encode(source.getvalue()).decode()
    result = {"timing": {}, "audio": audio}
    if artifacts is not None:
        result["artifacts"] = artifacts
    response = json.dumps(result)
    response = response.replace("/", r"\/")
    # Exercise payload splits at arbitrary positions, including between escaped slashes and '='.
    monkeypatch.setattr(yue2, "CHUNK", 101)
    calls = []

    def server(req):
        calls.append(json.loads(req.content))
        return httpx.Response(200, content=response.encode())

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
        client = Yue2(http, "http://yue.test")
        path = tmp_path / 'complete.json'
        payload = client.payload(BRIEF, seed=3, abc=supplied_score)
        await client.generate(payload, path)
    assert list(tmp_path.iterdir()) == [path]
    flac, abc = tmp_path / 'track.flac', tmp_path / 'score.abc'
    for _ in range(2):
        assert await Yue2.finish(path, flac, abc, supplied_score=supplied_score) == pytest.approx(.25)
        assert FLAC(flac).info.channels == 2 and FLAC(flac).info.sample_rate == 48000
        assert abc.read_text() == expected
    assert calls == [payload]


@pytest.mark.parametrize(("error", "kind"), [
    (httpx.ConnectError("connection"), YueOffline), (httpx.ConnectTimeout("connection"), YueOffline),
    (httpx.PoolTimeout("no connection"), YueOffline), (httpx.WriteError("outcome unknown"), YueUncertain),
    (httpx.ReadTimeout("outcome unknown"), YueUncertain), (503, YueUncertain), (422, YueError),
])
async def test_retry_classification_and_partial_file_cleanup(tmp_path, error, kind):
    def server(req):
        if isinstance(error, Exception):
            raise error
        return httpx.Response(error)

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
        client = Yue2(http, "http://yue.test")
        with pytest.raises(YueError) as caught:
            await client.generate(client.payload(BRIEF), tmp_path / 'complete.json')
    assert type(caught.value) is kind
    assert not list(tmp_path.iterdir())


async def test_bad_audio_and_size_limits_leave_no_playable_result(tmp_path, monkeypatch):
    monkeypatch.setattr(yue2, "MAX_RESPONSE", 8)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=b"x" * 9))) as http:
        client = Yue2(http, "http://yue.test")
        with pytest.raises(YueError, match="размер"):
            await client.generate(client.payload(BRIEF), tmp_path / "complete")
    assert not list(tmp_path.iterdir())
    path = tmp_path / 'complete'
    for body in ({"audio": "!", "artifacts": encoded_artifact()}, {"audio": "YWJjZA=="},
                 {"audio": "YWJjZA==", "artifacts": {"id": "score", "payload": "!"}}):
        path.write_text(json.dumps(body))
        with pytest.raises(YueError):
            await Yue2.finish(path, tmp_path / 'out.flac', tmp_path / 'out.abc')
        assert list(tmp_path.iterdir()) == [path]
