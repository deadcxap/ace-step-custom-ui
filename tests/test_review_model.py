import json

import httpx
import pytest

from app.clients.openrouter import OpenRouter, OpenRouterError


LINE = "🎸 Эхо, эхо, эхо."
LYRICS = f"[Verse]\r\n{LINE}\r\n\r[Chorus]\n{LINE}"
FINDING = {"line": 2, "quote": "эхо", "occurrence": 2,
           "basis": "streamer", "reason": "Пояснение для отмеченной фразы"}


def completed(findings, *, finish="stop", **message_fields):
    return {"choices": [{"finish_reason": finish,
                         "message": {"content": json.dumps({"findings": findings}), **message_fields}}],
            "usage": {"total_tokens": 72, "cost": 0.00052}}


async def test_review_sends_full_context_and_anchors_repeated_quotes_to_the_right_lines():
    later = {**FINDING, "line": 5, "basis": "twitch"}
    first = {**FINDING, "occurrence": 1}
    calls = []

    def send(request):
        body = json.loads(request.content)
        calls.append(body)
        assert request.url.path == "/api/v1/chat/completions"
        assert body["provider"]["require_parameters"]
        assert body["model"] == "example/model"
        assert body["reasoning"] == {"effort": "low"}
        schema = body["response_format"]["json_schema"]
        assert schema["strict"] and schema["name"] == "lyric_review"
        assert schema["schema"]["required"] == ["findings"]
        assert not schema["schema"]["additionalProperties"]
        assert schema["schema"]["properties"]["findings"]["maxItems"] == 64
        item = schema["schema"]["$defs"]["LyricFinding"]
        assert set(item["required"]) == set(FINDING)
        assert set(item["properties"]["basis"]["enum"]) == {"twitch", "streamer"}
        assert not item["additionalProperties"]
        system, user = body["messages"]
        assert system["role"] == "system" and user["role"] == "user"
        assert json.loads(user["content"]) == ["[Verse]", LINE, "", "[Chorus]", LINE]
        return httpx.Response(200, json=completed([later, FINDING, first]))

    usage = []
    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        router = OpenRouter(http, "example/model", "test", "low")
        findings = await router.review_lyrics(LYRICS, on_usage=usage.append)
    assert findings == [first, FINDING, later]
    assert len(calls) == 1
    assert usage == [{"total_tokens": 72, "cost_usd": "0.00052"}]


async def test_completed_review_with_no_findings():
    reply = httpx.Response(200, json=completed([]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: reply)) as http:
        assert await OpenRouter(http, "example/model", "test", "low").review_lyrics(LYRICS) == []


@pytest.mark.parametrize("reply", [
    completed([], finish="length"),
    completed([], finish="content_filter"),
    completed([], finish=None),
    completed([], refusal="provider details"),
    completed([], content="invalid JSON from provider"),
    completed([], content="{}"),
    {**completed([]), "error": {"message": "provider details"}},
    {"choices": [{**completed([])["choices"][0], "error": {"message": "provider details"}}]},
    completed([{**FINDING, "line": 3}]),  # blank line
    completed([{**FINDING, "line": 6}]),  # outside the song
    completed([{**FINDING, "line": "2"}]),
    completed([{**FINDING, "quote": "ЭХО"}]),
    completed([{**FINDING, "quote": "Эхо, эхо\nэхо"}]),
    completed([{**FINDING, "quote": " "}]),
    completed([{**FINDING, "reason": " "}]),
    completed([{**FINDING, "occurrence": 0}]),
    completed([{**FINDING, "occurrence": 3}]),
    completed([{**FINDING, "basis": "provider details"}]),
    completed([FINDING, {**FINDING, "quote": "хо", "occurrence": 3}]),
    completed([FINDING, FINDING]),
])
async def test_unusable_or_partial_review_is_never_reported_as_success(reply):
    calls = []
    charges = []

    def send(request):
        calls.append(request)
        return httpx.Response(200, json=reply)

    async with httpx.AsyncClient(transport=httpx.MockTransport(send)) as http:
        router = OpenRouter(http, "example/model", "test", "low")
        with pytest.raises(OpenRouterError, match="Проверка текста не завершилась") as error:
            await router.review_lyrics(LYRICS, on_usage=charges.append)
    assert "provider" not in str(error.value)
    assert len(calls) == len(charges) == 1
