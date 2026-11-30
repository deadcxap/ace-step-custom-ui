import json
import sqlite3

import httpx
import pytest
from pydantic import ValidationError

from app.briefs import Brief
from app.clients.openrouter import OpenRouter
from app.storage import Storage
from app.usage import add_usage, empty_usage


SONG = {"style": "swing jazz", "lyrics": "[Verse]\nКот", "bpm": 110, "time": "4", "duration": 90,
        "instrumental": False}


def completion(content):
    return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(content)}}]})


def test_language_inference_and_manual_override():
    assert Brief(**SONG).language == "ru"
    assert Brief(**{**SONG, "lyrics": "[Verse]\nCat"}).language == "en"
    assert Brief(**SONG, language="en").language == "en"
    assert Brief(**{k: v for k, v in SONG.items() if k != "time"}).time == "4"


async def test_openrouter_records_both_billed_attempts_before_validating_lyrics():
    responses = iter([
        {"choices": [], "usage": {"total_tokens": 55, "cost": 0.00123}},
        {"choices": [{"message": {"content": json.dumps({**SONG, "reject": False})}}],
         "usage": {"total_tokens": 75, "cost": 0.00006}},
    ])
    charges = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda _: httpx.Response(200, json=next(responses))
    )) as http:
        await OpenRouter(http, "test/model", "test", "low").generate("Песня", on_usage=charges.append)
    assert charges == [{"total_tokens": 55, "cost_usd": "0.00123"},
                       {"total_tokens": 75, "cost_usd": "0.00006"}]
    assert add_usage(charges[0], charges[1]) == {"total_tokens": 130, "cost_usd": "0.00129"}


@pytest.mark.parametrize(("usage", "expected"), [
    (None, {"total_tokens": None, "cost_usd": None}),
    ({"cost": 0, "total_tokens": 0}, {"total_tokens": 0, "cost_usd": "0"}),
    ({"cost": "invalid", "total_tokens": 10}, {"total_tokens": 10, "cost_usd": None}),
    ({"cost": 0.001, "total_tokens": True}, {"total_tokens": None, "cost_usd": "0.001"}),
])
async def test_accounting_survives_missing_usage_and_rejected_regeneration(usage, expected):
    reply = {"choices": [{"message": {"content": json.dumps({**SONG, "reject": True})}}],
             "usage": usage}
    charges = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply))) as http:
        with pytest.raises(ValueError, match="отклонён"):
            await OpenRouter(http, "test/model", "test", "low").generate("Песня", on_usage=charges.append)
    assert charges == [expected]


@pytest.mark.parametrize(("failure", "expected"), [
    (httpx.ConnectTimeout("before send"), []),
    (httpx.ReadTimeout("after send"), [{"total_tokens": None, "cost_usd": None}]),
    (httpx.Response(401), []),
    (httpx.Response(502), [{"total_tokens": None, "cost_usd": None}]),
    (httpx.Response(400, json={"usage": {"total_tokens": 3, "cost": 0}}), [{"total_tokens": 3, "cost_usd": "0"}]),
])
async def test_accounting_when_openrouter_request_fails(failure, expected):
    def fail(request):
        if isinstance(failure, httpx.RequestError):
            raise failure
        return failure

    charges = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail)) as http:
        with pytest.raises(ValueError, match="OpenRouter"):
            await OpenRouter(http, "test/model", "test", "low").generate("Песня", on_usage=charges.append)
    assert charges == expected


def test_draft_accounting_persists_edits_and_unknown_legacy_cost(tmp_path):
    with sqlite3.connect(tmp_path / "panel.sqlite3") as old:
        old.execute("""CREATE TABLE draft (id TEXT PRIMARY KEY, request TEXT NOT NULL, brief TEXT NOT NULL,
                    reference_id TEXT, revision INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL)""")
        old.execute("INSERT INTO draft (id,request,brief,created) VALUES ('old','old',?,1)", (json.dumps(SONG),))
    store = Storage(tmp_path, "test", "test")
    assert store.draft("old")["usage"] is None
    sample = {"total_tokens": 8, "cost_usd": "0.0011"}
    store.add_usage("old", sample)
    assert store.draft("old")["usage"] == {"total_tokens": None, "cost_usd": None}
    key = store.create_draft("new", SONG, usage=add_usage(empty_usage(), sample))["id"]
    store.add_usage(key, {"total_tokens": 2, "cost_usd": None})
    store.add_usage(key, sample)
    assert store.update_draft(key, SONG, None, revision=0)
    assert Storage(tmp_path, "test", "test").draft(key)["usage"] == {"total_tokens": 18, "cost_usd": None}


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


@pytest.mark.parametrize("instrumental", [True, False])
async def test_regeneration_retries_wrong_mode_with_the_same_manual_choice(instrumental):
    prompts = []

    def send(request):
        prompts.append(json.loads(request.content)["messages"][0]["content"])
        selected = instrumental if len(prompts) == 2 else not instrumental
        lyrics = "" if selected else SONG["lyrics"]
        return completion({**SONG, "reject": False, "instrumental": selected, "lyrics": lyrics})

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        result = await OpenRouter(http, "example/singer", "test", "low").generate(
            "Музыка для эфира", instrumental=instrumental)
    assert result.instrumental is instrumental
    assert result.lyrics == ("" if instrumental else SONG["lyrics"])
    assert len(prompts) == 2
    assert all(f"the streamer selected instrumental={str(instrumental).lower()}" in text for text in prompts)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reply", "expected", "count"),
    [
        ({**SONG, "lyrics": "", "reject": False}, "дважды", 2),
        ({**SONG, "lyrics": "[Instrumental]", "reject": False}, "дважды", 2),
        ({**SONG, "instrumental": True, "reject": False}, "дважды", 2),
        ({**{k: v for k, v in SONG.items() if k != "instrumental"}, "reject": False}, "дважды", 2),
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
