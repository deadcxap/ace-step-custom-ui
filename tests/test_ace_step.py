import json
import shutil
import subprocess
from email import policy
from email.parser import BytesParser

import httpx
import pytest

from app.clients.ace_step import AceError, AceStep, SubmissionUncertain
from app.queue import _mp3_seconds


BRIEF = {"style": "groove metal", "lyrics": "[Verse]\nПесня кота", "bpm": 115, "duration": 60}


@pytest.mark.parametrize("with_reference", [False, True])
@pytest.mark.parametrize("duration", [None, 60, 240])
@pytest.mark.parametrize("instrumental", [False, True])
async def test_verified_request_fields_and_preset_upload(tmp_path, with_reference, duration, instrumental):
    def server(req):
        assert req.url.path == "/release_task" and req.method == "POST"
        assert req.headers["authorization"] == "Bearer example"
        expected = {
            "prompt": BRIEF["style"], "lyrics": BRIEF["lyrics"], "bpm": 115,
            "vocal_language": "ru", "time_signature": "4",
            "thinking": True, "use_cot_caption": False, "batch_size": 1, "audio_format": "flac",
        }
        if instrumental:
            expected.update(lyrics="[Instrumental]", vocal_language="unknown", use_cot_language=False)
        if duration is not None:
            expected["audio_duration"] = duration
        if with_reference:
            header = ("Content-Type: " + req.headers["content-type"] + "\r\n\r\n").encode()
            message = BytesParser(policy=policy.default).parsebytes(header + req.content)
            fields = {p.get_param("name", header="content-disposition"): p for p in message.iter_parts()}
            audio = fields.pop("reference_audio")
            assert audio.get_payload(decode=True) == b"approved clip"
            assert audio.get_filename() == "reference.wav"
            assert set(fields) == set(expected)
            for key, value in expected.items():
                assert fields[key].get_payload(decode=True).decode() == (
                    str(value).lower() if isinstance(value, bool) else str(value)
                )
        else:
            assert json.loads(req.content) == expected
        return httpx.Response(200, json={"data": {"task_id": "123", "queue_position": 0}})

    clip = tmp_path / "approved.wav"
    clip.write_bytes(b"approved clip")
    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
        client = AceStep(http, "http://ace.test/", "example")
        brief = {**BRIEF, "duration": duration}
        if instrumental:
            # The editor retains hidden words and their language while this mode is selected.
            brief.update(instrumental=True, language="ru")
        assert await client.submit(brief, clip if with_reference else None) == "123"


@pytest.mark.parametrize(("stage", "label"), [
    ("Phase 1: Generating CoT metadata (once for all items)...", "Подготавливаем музыкальные параметры"),
    ("Phase 2: Generating audio codes for 1 items...", "Создаём аудиокоды"),
    ("Preparing inputs...", "Подготавливаем данные для генерации"),
    ("Generating music (batch size: 1)...", "Генерируем музыку"),
    ("Decoding audio...", "Декодируем аудио"),
    ("Preparing audio data...", "Подготавливаем файл"),
])
async def test_nested_progress(stage, label):
    def server(req):
        assert req.url.path == "/query_result"
        assert json.loads(req.content) == {"task_id_list": ["123"]}
        result = json.dumps([{"progress": 0.689, "stage": stage}])
        return httpx.Response(200, json={"data": [{"task_id": "123", "status": 0,
                                                    "progress_text": "shared log", "result": result}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
        update = await AceStep(http, "http://ace.test", "example").query("123")
        assert (update.status, update.stage, update.progress) == (0, label, 69)


async def test_audio_route_is_relative_and_redirects_are_not_followed(tmp_path):
    visited = []

    def server(req):
        visited.append(req.url.host)
        return httpx.Response(302, headers={"Location": "https://other.test/download"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(server), follow_redirects=True) as http:
        client = AceStep(http, "http://ace.test", "example")
        with pytest.raises(AceError):
            await client.save_audio("https://other.test/v1/audio?path=clip", tmp_path / "out.mp3")
        assert not visited
        with pytest.raises(AceError):
            await client.save_audio("/v1/audio?path=clip", tmp_path / "out.mp3")
    assert visited == ["ace.test"] and not list(tmp_path.iterdir())


async def test_lost_ack_is_distinct_from_connect_failure():
    async def read_error(req):
        raise httpx.ReadTimeout("lost response")

    async with httpx.AsyncClient(transport=httpx.MockTransport(read_error)) as http:
        with pytest.raises(SubmissionUncertain):
            await AceStep(http, "http://ace.test", "example").submit(BRIEF, None)

    async def connect_error(req):
        raise httpx.ConnectError("unreachable")

    async with httpx.AsyncClient(transport=httpx.MockTransport(connect_error)) as http:
        with pytest.raises(AceError, match="Нет связи") as error:
            await AceStep(http, "http://ace.test", "example").submit(BRIEF, None)
        assert not isinstance(error.value, SubmissionUncertain)


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for local transcoding")
async def test_flac_download_and_fixed_mp3_bitrate(tmp_path):
    flac = subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
         "-t", "0.25", "-f", "flac", "pipe:1"], check=True, capture_output=True,
    ).stdout

    def server(req):
        assert req.url.path == "/v1/audio" and req.headers["authorization"] == "Bearer example"
        return httpx.Response(200, content=flac)

    dest = tmp_path / "track.mp3"
    async with httpx.AsyncClient(transport=httpx.MockTransport(server)) as http:
        await AceStep(http, "http://ace.test", "example").save_audio("/v1/audio?path=a.flac", dest)
    assert _mp3_seconds(dest) == pytest.approx(0.25, abs=0.05)
    mp3 = dest.read_bytes()
    offset = 0
    if mp3.startswith(b"ID3"):
        size = 0
        for byte in mp3[6:10]:
            size = size * 128 + byte
        offset = size + 10
    assert mp3[offset] == 0xff and (mp3[offset + 1] & 0xfe) == 0xfa  # MPEG-1 Layer III
    assert mp3[offset + 2] >> 4 == 14  # bitrate index 14 corresponds to 320 kbps
    assert list(tmp_path.iterdir()) == [dest]
