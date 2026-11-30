import json

import httpx
import pytest
from pydantic import ValidationError

from app.briefs import Brief
from app.clients.openrouter import OpenRouter


SONG = {"style": "swing jazz", "lyrics": "[Verse]\nКот", "bpm": 110, "time": "4", "duration": 90}


def completion(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(content)}}]})


def test_language_inference_and_manual_override():
    assert Brief(**SONG).language == "ru"
    assert Brief(**{**SONG, "lyrics": "[Verse]\nCat"}).language == "en"
    assert Brief(**SONG, language="en").language == "en"
    assert Brief(**{k: v for k, v in SONG.items() if k != "time"}).time == "4"


def test_manual_duration_accepts_auto_and_the_supported_range():
    assert Brief(**{k: v for k, v in SONG.items() if k != "duration"}).duration is None
    for seconds in (None, 10, 90, 215, 600):
        assert Brief(**{**SONG, "duration": seconds}).duration == seconds
    for invalid in (9, 601, 90.5, "90"):
        with pytest.raises(ValidationError):
            Brief(**{**SONG, "duration": invalid})


@pytest.mark.asyncio
@pytest.mark.parametrize("seconds", [None, 180])
async def test_retry_an_invalid_brief_once_with_strict_schema(seconds):
    requests = []

    def send(request):
        assert request.url.path == "/api/v1/chat/completions"
        assert request.headers["authorization"] == "Bearer test-only"
        body = json.loads(request.content)
        requests.append(body)
        assert body["model"] == "example/singer"
        assert body["provider"] == {"require_parameters": True}
        assert body["reasoning"] == {"effort": "low"}
        schema = body["response_format"]["json_schema"]
        assert schema["strict"] and schema["schema"]["additionalProperties"] is False
        assert set(schema["schema"]["required"]) == set(SONG) | {"reject"}
        types = schema["schema"]["properties"]["duration"]["anyOf"]
        assert {item["type"] for item in types} == {"integer", "null"}
        return completion({**SONG, "reject": False, "duration": seconds,
                           "bpm": "loud" if len(requests) == 1 else 110})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        brief = await OpenRouter(http, "example/singer", "test-only", "low").generate("Песня")
    assert brief.lyrics == SONG["lyrics"]
    assert brief.duration == seconds
    assert len(requests) == 2


async def test_missing_meter_uses_common_time_without_retrying():
    requests = []
    reply = {**SONG, "reject": False}
    del reply["time"]

    def send(request):
        requests.append(request)
        schema = json.loads(request.content)["response_format"]["json_schema"]["schema"]
        assert "time" in schema["required"]
        return completion(reply)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        brief = await OpenRouter(http, "example/singer", "test", "low").generate("Песня")
    assert brief.time == "4"
    assert len(requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected", "count"),
    [
        ({**SONG, "lyrics": "", "reject": False}, "дважды", 2),
        ({**SONG, "time": "7", "reject": False}, "дважды", 2),
        ({**SONG, "duration": 9, "reject": False}, "9 с. Укажите от 10 до 600", 1),
        ({**SONG, "duration": 720, "reject": False}, "720 с. Укажите от 10 до 600", 1),
        ({**SONG, "style": "", "lyrics": "", "reject": True}, "отклонён", 1),
    ],
)
async def test_invalid_and_rejected_are_distinct(reply, expected, count):
    calls = []

    def send(request):
        calls.append(request)
        return completion(reply)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        with pytest.raises(ValueError, match=expected):
            await OpenRouter(http, "example/singer", "test", "low").generate("Песня")
    assert len(calls) == count


@pytest.mark.asyncio
@pytest.mark.parametrize("supports_schema", [True, False])
async def test_startup_checks_structured_outputs_per_endpoint(supports_schema):
    def send(request):
        assert request.method == "GET"
        assert request.url.path == "/api/v1/models/example/singer/endpoints"
        providers = [{"supported_parameters": ["response_format"]}]
        if supports_schema:
            providers.append({"supported_parameters": ["structured_outputs"]})
        return httpx.Response(200, json={"data": {"endpoints": providers}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        router = OpenRouter(http, "example/singer", "test", "low")
        if supports_schema:
            await router.check_model()
        else:
            with pytest.raises(ValueError, match="структурированных ответов"):
                await router.check_model()
