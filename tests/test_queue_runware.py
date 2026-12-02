"""Persist Runware's single paid submission and independently retry FLAC delivery."""

import json
import shutil
from uuid import uuid4

import httpx
import pytest

from app.clients.runware import LOST_RESULT, Runware
from app.queue import Queue
from tests.fakes import test_audio_flac as sample_flac
from tests.test_queue import BRIEF
from tests.test_runware_client import AUDIO, ENDPOINT, MODEL


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the streamed FLAC fixture")
@pytest.mark.parametrize("initial_responses", ["404s", "incomplete-files", "incomplete-frames"])
async def test_download_schedule_survives_restart_and_serves_private_flac(tmp_path, initial_responses):
    posts = []
    downloads = []
    now = 1000
    audio_id = str(uuid4())
    audio = sample_flac()

    def declare_length(content, samples):
        # STREAMINFO packs the sample rate, channel count, bit depth and sample count together.
        fixed = bytearray(content)
        prefix = int.from_bytes(fixed[18:26], "big") & ~((1 << 36) - 1)
        fixed[18:26] = (prefix | samples).to_bytes(8, "big")
        return bytes(fixed)

    responses = [httpx.Response(404), httpx.Response(404)]
    if initial_responses != "404s":
        audio = declare_length(audio, 96000)
        header_only = bytearray(audio[:42])
        header_only[4] |= 0x80  # STREAMINFO is the last metadata block in this file.
        short = audio[:-500] if initial_responses == "incomplete-files" else declare_length(audio, 100608)
        responses = [httpx.Response(200, content=bytes(header_only)), httpx.Response(200, content=short)]

    def respond(req):
        if req.method == "POST":
            task, = json.loads(req.content)
            posts.append(task)
            return httpx.Response(200, json={"data": [{"taskUUID": task["taskUUID"], "audioUUID": audio_id,
                                                       "audioURL": AUDIO, "seed": 101, "cost": 0.0081}]})
        assert req.method == "GET" and str(req.url) == AUDIO and "authorization" not in req.headers
        downloads.append(now)
        if responses:
            return responses.pop(0)
        return httpx.Response(200, content=audio)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        store = Queue(tmp_path, None, download_http=http)
        store.configure_engine("runware", Runware(http, ENDPOINT, "fake", MODEL))
        store.now = lambda: now
        store.enqueue("job", "Заявка", BRIEF, owner="artist")
        await store._step()
        assert len(posts) == 1 and not downloads
        initial = await store.history_detail("job", "artist")
        assert "cost" not in initial["runware"] and initial["payload"] == posts[:1]
        assert initial["lyrics"] == BRIEF["lyrics"] and "private-test" not in json.dumps(initial)
        now += 14.99
        await store._step()
        assert not downloads
        now = 1015
        await store._step()
        assert store.state("artist")[0]["status"] != "ready" and not list(store.tracks.iterdir())
        now = 1024.99
        await store._step()
        # A new worker with a different active engine can still download the already paid file.
        store = Queue(tmp_path, None, download_http=http)
        store.now = lambda: now
        store._recover_files()
        await store._step()
        now = 1025
        await store._step()
        assert store.state("artist")[0]["status"] != "ready" and not list(store.tracks.iterdir())
        now = 1035
        await store._step()
        assert downloads == [1015, 1025, 1035] and len(posts) == 1
        assert store.state("artist")[0]["status"] == "ready"
        assert store.media("job", "artist").read_bytes() == audio
        assert store.score("job", "artist") is None
        admin = await store.history_detail("job", None, include_runware_cost=True)
        assert admin["runware"] == {"taskUUID": posts[0]["taskUUID"], "audioUUID": audio_id, "seed": 101, "cost": 0.0081}
        assert admin["duration_seconds"] == 2 and "private-test" not in json.dumps(admin)
        store.delete("job", "artist")
        assert not list(store.tracks.iterdir())
        with store._db() as db:
            assert tuple(db.execute("SELECT payload,runware_result,audio_route,next_download,download_until FROM jobs").fetchone()) == (None,) * 5


@pytest.mark.parametrize("failure", ["timeout", "connect", "interrupted"])
async def test_failed_or_interrupted_paid_request_is_never_replayed(tmp_path, failure):
    requests = []

    def respond(req):
        requests.append(req)
        raise (httpx.ReadTimeout("fake") if failure == "timeout" else httpx.ConnectError("fake"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        cloud = Runware(http, ENDPOINT, "private", MODEL)
        queue = Queue(tmp_path, None)
        queue.configure_engine("runware", cloud)
        queue.enqueue("song", "Песня", BRIEF)
        if failure == "interrupted":
            _, fresh = queue._next()
            assert fresh
            # The process disappeared after committing the intent, before receiving its response.
        else:
            await queue._step()
        restarted = Queue(tmp_path, None)
        restarted.configure_engine("runware", cloud)
        restarted._recover_files()
        for _ in range(3):
            await restarted._step()
        job, = restarted.state()
        assert job["status"] == "failed" and job["error"] == LOST_RESULT and not restarted.busy()
        assert len(requests) == (0 if failure == "interrupted" else 1)
        restarted.enqueue("song2", "Повтор", BRIEF)
        first = await restarted.history_detail("song")
        second = await restarted.history_detail("song2")
        assert first["runware"]["taskUUID"] != second["runware"]["taskUUID"]


async def test_download_window_expires_without_paying_again(tmp_path):
    methods = []
    now = 5000

    def respond(req):
        methods.append(req.method)
        if req.method == "POST":
            task, = json.loads(req.content)
            return httpx.Response(200, json={"data": [{"taskUUID": task["taskUUID"], "audioUUID": str(uuid4()),
                                                       "audioURL": AUDIO, "seed": 5, "cost": 0.01}]})
        if len(methods) == 2:
            raise httpx.ReadError("fake")
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        queue = Queue(tmp_path, None, download_http=http)
        queue.now = lambda: now
        queue.configure_engine("runware", Runware(http, ENDPOINT, "test", MODEL))
        queue.enqueue("song", "Песня", BRIEF)
        await queue._step()
        now += 15
        await queue._step()
        now += 10
        await queue._step()
        now = 5180
        resumed = Queue(tmp_path, None, download_http=http)
        resumed.now = lambda: now
        await resumed._step()
        assert methods == ["POST", "GET", "GET"] and not resumed.busy()
        job, = resumed.state()
        assert job["status"] == "failed"
        assert "3 минуты" in job["error"] and "private-test" not in str(job)
        detail = await resumed.history_detail("song", include_runware_cost=True)
        assert detail["runware"]["cost"] == 0.01 and "private-test" not in str(detail)
        with resumed._db() as db:
            assert db.execute("SELECT audio_route FROM jobs").fetchone()[0] == AUDIO


async def test_validation_never_starts_runware(tmp_path):
    def unexpected(request):
        pytest.fail("A rejected draft must not call Runware")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as http:
        store = Queue(tmp_path, None)
        store.configure_engine("runware", None)
        with pytest.raises(ValueError, match="RUNWARE_API_KEY"):
            store.enqueue("nokey", "Нет ключа", BRIEF)
        store.configure_engine("runware", Runware(http, ENDPOINT, "local-test-key", MODEL))
        for field in ({"style": "s"}, {"lyrics": "abcdefghi"}, {"lyrics": "я" * 3001}):
            with pytest.raises(ValueError):
                store.enqueue("invalid", "Ошибка", {**BRIEF, **field})
        with pytest.raises(ValueError, match="аудиореференсы"):
            store.enqueue("clip", "Клип", BRIEF, tmp_path / "ref.wav")
        await store._step()
        assert not store.state()
