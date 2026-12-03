import json
from uuid import UUID

import httpx
import pytest

from app.clients.openrouter import OpenRouter
from app.runware_brief import runware_task


SONG = {"style": "guitar pop", "bpm": 120, "time": "4", "duration": None,
        "language": "en", "instrumental": False, "lyrics": "[Verse]\n" + "Long evening\n" * 22}
MODEL = "runware:ace-step@v1.5-xl-turbo"


def test_vocal_task_matches_the_runware_contract():
    task, = runware_task(SONG, MODEL)
    task_id = task.pop("taskUUID")
    assert UUID(task_id).version == 4 and str(UUID(task_id)) == task_id
    assert runware_task(SONG, MODEL)[0]["taskUUID"] != task_id
    assert task == {"taskType": "audioInference", "positivePrompt": "guitar pop", "duration": 104,
                    "model": MODEL, "outputFormat": "FLAC", "includeCost": True,
                    "settings": {"bpm": 120, "timeSignature": 4, "vocalLanguage": "en", "lyrics": SONG["lyrics"]}}


@pytest.mark.parametrize(("changes", "seconds"), [
    ({"duration": 10}, 30), ({"duration": 30}, 30), ({"duration": 186}, 186), ({"duration": 600}, 300),
    ({"time": "6"}, 78), ({"time": "3"}, 78), ({"time": "2"}, 52),
    ({"lyrics": "introductory line"}, 30), ({"lyrics": "short line\n" * 200}, 300),
])
def test_requested_and_estimated_duration(changes, seconds):
    assert runware_task({**SONG, **changes}, MODEL)[0]["duration"] == seconds


@pytest.mark.parametrize(("changes", "message"), [
    ({"style": "x"}, "стиля"), ({"style": "x" * 3001}, "стиля"), ({"lyrics": "ninechars"}, "9 символов"),
    ({"lyrics": "[Verse]\r\n" + "🎵" * 2993}, "3001 символов"),
    ({"instrumental": True, "lyrics": ""}, "длительность инструментала"),
])
def test_invalid_cloud_brief_is_rejected(changes, message):
    with pytest.raises(ValueError, match=message):
        runware_task({**SONG, **changes}, MODEL)


def test_exact_limits_and_instrumental_hidden_words():
    song = {**SONG, "lyrics": "[Verse]\r\n" + "🎵" * 2992, "style": "s" * 3000}
    settings = runware_task(song, MODEL)[0]["settings"]
    assert settings["lyrics"] == song["lyrics"].replace("\r\n", "\n")
    instrumental = runware_task({**song, "instrumental": True, "duration": 35}, MODEL)[0]
    assert instrumental["settings"]["lyrics"] == "[Instrumental]"
    assert instrumental["settings"]["vocalLanguage"] == "unknown"


async def test_songwriter_receives_cloud_limit_for_creation_and_regeneration_only():
    requests = []
    over_limit = "x" * 3001

    def respond(request):
        requests.append(json.loads(request.content)["messages"][0]["content"])
        reply = {key: value for key, value in SONG.items() if key != "language"}
        reply.update(lyrics=over_limit, reject=False)
        return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(reply)}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        router = OpenRouter(http, "test/songwriter", "test", "low")
        for engine, mode in (("runware", None), ("runware", False), ("ace_step", None), ("yue2", False)):
            brief = await router.generate("A railway song", engine=engine, instrumental=mode)
            assert brief.lyrics == over_limit  # The editor retains the whole text for correction.

    assert len(requests) == 4
    for prompt in requests[:2]:
        assert "Runware" in prompt and "3000" in prompt and "line breaks" in prompt
    assert all("Runware" not in prompt for prompt in requests[2:])
