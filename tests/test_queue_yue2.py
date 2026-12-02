"""Both engines share one durable execution slot across private studios."""

import asyncio
import base64
import io
import json
import shutil
import wave
from types import SimpleNamespace

import httpx
import pytest

import app.queue as queue_module
from app.clients.ace_step import AceStep
from app.clients.yue2 import Yue2, YueError, YueUncertain
from app.health import Health, ServiceClient, check_endpoint
from app.queue import Queue
from tests.test_queue import BRIEF, Generator


class YueGenerator(Yue2):
    def __init__(self, url="http://yue.test"):
        super().__init__(None, url)
        self.sent = []
        self.failure = None
        self.gate = None

    async def generate(self, payload, response_path):
        self.sent.append(payload)
        if self.gate is not None:
            await self.gate.wait()
        if self.failure:
            raise self.failure
        response_path.write_text("a complete reply")

    async def finish(self, response_path, audio_path, score_path, *, supplied_score=None):
        assert response_path.read_text() == "a complete reply"
        audio_path.write_bytes(b"test FLAC")
        score_path.write_text(supplied_score or "X:1")
        return 12.5


def yue_queue(tmp_path, generator):
    queue = Queue(tmp_path, None)
    queue.configure_engine("yue2", generator)
    return queue


async def test_history_reads_legacy_submitted_score_even_before_audio_exists(tmp_path):
    queue = yue_queue(tmp_path, YueGenerator())
    score = ("M:6/8\nQ:1/4=100\n% intro\n[V:Vocal] Z2|\n[V:Ins] Z2|\n"
             "% verse\n[V:Vocal] A2|\n[V:Ins] D2|\n")
    queue.enqueue("edited", "Песня", BRIEF, abc=score)
    queue.enqueue("unusual", "Старая партитура", BRIEF, abc="X:1\nK:C\nC|")
    queue.enqueue("direct", "Без партитуры", BRIEF)
    with queue._db() as db:
        db.execute("ALTER TABLE jobs DROP COLUMN selection")

    restarted = Queue(tmp_path, Generator())  # History must use the job's original engine.
    edited = await restarted.history_detail("edited")
    assert not edited["has_score"] and edited["brief"] == BRIEF
    assert edited["score_parameters"] == {"meter": "6/8", "tempo": 100, "bars": 3, "intro_bars": 2,
                                         "duration_seconds": 5.4, "trim_intro_blocks": None, "trimmed_bars": None}
    unusual = await restarted.history_detail("unusual")
    assert unusual["score_parameters"] is None and unusual["brief"] == BRIEF
    assert unusual["payload"]["request"]["options"]["abc"] == "X:1\nK:C\nC|"
    assert (await restarted.history_detail("direct"))["score_parameters"] is None


async def test_yue_synchronous_request_time_and_durable_local_finishing(tmp_path, monkeypatch):
    yue = YueGenerator()
    yue.gate = asyncio.Event()
    queue = yue_queue(tmp_path, yue)
    now = 1000
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    approved_score = "X:42\nQ:1/4=120\n[V:Vocal] A2|"
    queue.enqueue("song", "Первая", BRIEF, abc=approved_score, seed=55, owner="dj")
    queue.enqueue("other", "Вторая", BRIEF)
    work = asyncio.create_task(queue._step())
    await asyncio.sleep(0)
    try:
        assert len(yue.sent) == 1
        assert yue.sent[0]["request"]["seed"] == 55 and yue.sent[0]["request"]["options"]["abc"] == approved_score
        now += 183
        job, = queue.state("dj")
        assert (job["status"], job["elapsed_seconds"], job["progress"]) == ("running", 183, None)
        assert job["engine"] == "yue2" and job["last_response_seconds"] is None
        assert queue.state()[0]["status"] == "queued"
        assert not queue.uncertain()
        with pytest.raises(ValueError):
            queue.release_uncertain("job-song")
    finally:
        yue.gate.set()
        await work

    # A kill immediately after download leaves the response ready to encode without another POST.
    resumed = yue_queue(tmp_path, yue)
    resumed._recover_files()
    await resumed._step()
    assert len(yue.sent) == 1
    assert resumed.media("song", "dj").suffix == ".flac"
    assert resumed.score("song", "dj").read_text() == approved_score
    assert resumed.media("song") is None and resumed.score("song") is None
    detail = await resumed.history_detail("song", "dj")
    assert detail["engine"] == "yue2" and detail["has_score"] and detail["duration_seconds"] == 12.5
    assert detail["lyrics"] == BRIEF["lyrics"] and detail["payload"] == yue.sent[0]
    assert not list(resumed.staging.iterdir())
    resumed.clear_history("dj")
    assert not list(resumed.tracks.iterdir()) and resumed.busy()
    await resumed._step()
    assert len(yue.sent) == 2


async def test_acknowledged_error_and_uncertainty_have_different_recovery(tmp_path, monkeypatch):
    now = 1000
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    yue = YueGenerator()
    queue = yue_queue(tmp_path, yue)
    for name in ("bad", "lost", "next"):
        queue.enqueue(name, name, BRIEF)
    yue.failure = YueError("Запрос отклонён")
    await queue._step()
    assert queue.state()[0]["status"] == "failed"
    yue.failure = YueUncertain("Обрыв")
    yue.gate = asyncio.Event()
    work = asyncio.create_task(queue._step())
    await asyncio.sleep(0)
    now += 60
    yue.gate.set()
    await work
    assert queue.state()[1]["status"] == "uncertain" and not queue.state()[1]["deletable"]
    assert queue.state()[1]["elapsed_seconds"] == 60
    now += 3600
    restarted = yue_queue(tmp_path, yue)
    restarted._recover_files()
    await restarted._step()
    assert (await restarted.history_detail("lost"))["elapsed_seconds"] == 60
    assert len(yue.sent) == 2
    assert restarted.uncertain() and restarted.busy()
    with pytest.raises(ValueError):
        restarted.release_uncertain("job-bad")
    with pytest.raises(ValueError):
        restarted.delete("lost")
    now += 3600
    restarted.release_uncertain(restarted.uncertain_token())
    assert restarted.state()[1]["status"] == "failed"
    assert restarted.state()[1]["elapsed_seconds"] == 60
    assert (await restarted.history_detail("lost"))["elapsed_seconds"] == 60
    with pytest.raises(ValueError):
        restarted.release_uncertain("job-lost")
    yue.failure = None
    await restarted._step()
    assert len(yue.sent) == 3


async def test_local_recovery_after_interruption_before_or_after_complete_response(tmp_path):
    yue = YueGenerator()
    for key, complete in [("interrupted", False), ("finished", True)]:
        queue = yue_queue(tmp_path, yue)
        queue.enqueue(key, key, BRIEF)
        row, fresh = queue._next()
        assert fresh
        response = queue.staging / f"{row['seq']}.json"
        if complete:
            response.write_text("a complete reply")
        else:
            response.with_suffix(".json.partial").write_text("trunc")
        restarted = yue_queue(tmp_path, yue)
        restarted._recover_files()
        await restarted._step()
        if complete:
            assert restarted.media(key).read_bytes() == b"test FLAC"
        else:
            assert restarted.uncertain_token() == "job-" + key
            restarted.release_uncertain(restarted.uncertain_token())
        assert not yue.sent
        restarted.delete(key)
        assert not list(restarted.staging.iterdir()) and not list(restarted.tracks.iterdir())


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for local transcoding")
async def test_restart_finishes_a_downloaded_yue_result_without_any_generator(tmp_path):
    queue = yue_queue(tmp_path, YueGenerator())
    score = "X:1\nM:4/4\nQ:1/4=100\nK:C\n"
    queue.enqueue("complete", "Готовый ответ", BRIEF, abc=score)
    queue.enqueue("next", "Следующая заявка", BRIEF)
    row, fresh = queue._next()
    assert fresh
    wav = io.BytesIO()
    with wave.open(wav, "wb") as stream:
        stream.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(48000))
    data = {"audio": base64.b64encode(wav.getvalue()).decode()}
    (queue.staging / f"{row['seq']}.json").write_text(json.dumps(data))

    restarted = Queue(tmp_path, None)
    restarted._recover_files()
    assert restarted.state()[0]["stage"] == "Сохраняем FLAC и партитуру"
    await restarted._step()
    assert restarted.media("complete").read_bytes().startswith(b"fLaC")
    assert restarted.score("complete").read_text() == score
    assert (await restarted.history_detail("complete"))["duration_seconds"] == pytest.approx(.25)
    await restarted._step()
    assert restarted.state()[1]["status"] == "queued" and not restarted.uncertain()


async def test_offline_gate_and_cross_studio_configuration_pinning(tmp_path):
    yue = YueGenerator()
    queue = yue_queue(tmp_path, yue)
    probed = []
    queue.can_submit = lambda: probed.append(True) or False
    await queue._step()
    assert not probed
    queue.enqueue("key", "Заказ", BRIEF, owner="other")
    await queue._step()
    assert probed and not yue.sent and queue.state("other")[0]["status"] == "queued"
    assert queue.required_configuration() == {"engine": "yue2", "configuration_id": yue.configuration_id}
    for engine, client in [("ace_step", Generator()), ("yue2", YueGenerator("http://different.test"))]:
        resumed = Queue(tmp_path, None)
        resumed.configure_engine(engine, client)
        await resumed._step()
        assert resumed.state("other")[0]["status"] == "queued"
        with pytest.raises(ValueError, match="Восстановите"):
            resumed.enqueue("no-redirect", "Следующая", BRIEF)
    queue.can_submit = lambda: True
    await queue._step()
    assert len(yue.sent) == 1


async def test_plan_and_generation_share_one_persistent_gpu_slot(tmp_path):
    yue = YueGenerator()
    queue = yue_queue(tmp_path, yue)
    other_process = yue_queue(tmp_path, yue)
    async with queue.plan_slot():
        assert other_process.busy() and not queue.uncertain()
        with pytest.raises(ValueError, match="Дождитесь"):
            async with other_process.plan_slot():
                pytest.fail("A second planner acquired the GPU")
        other_process._recover_files()
        queue.enqueue("order", "Песня", BRIEF)
        await other_process._step()
        assert not other_process.uncertain() and not yue.sent
    with pytest.raises(ValueError, match="Дождитесь"):
        async with queue.plan_slot():
            pytest.fail("The planner skipped an approved order")
    await other_process._step()
    await other_process._step()
    assert not queue.busy() and len(yue.sent) == 1
    with pytest.raises(YueError):
        async with queue.plan_slot():
            raise YueError("Rejected")
    assert not queue.busy()
    with pytest.raises(YueUncertain):
        async with queue.plan_slot():
            raise YueUncertain("Connection lost")
    token = queue.uncertain_token()
    assert token.startswith("plan-")
    queue.release_uncertain(token)
    assert not queue.busy()
    # Persisted intent after a hard process kill: the process's OS lock was released.
    with queue._db() as db:
        db.execute("INSERT INTO gpu_plan VALUES(1,?,'running',?)", ("after-crash", yue.configuration_id))
    other_process._recover_files()
    assert queue.uncertain_token() == "plan-after-crash"
    with pytest.raises(ValueError):
        queue.release_uncertain(token)
    queue.release_uncertain("plan-after-crash")
    assert not queue.busy()


@pytest.mark.parametrize("engine", ["ace_step", "yue2"])
async def test_generator_disappears_after_health_check_without_consuming_submission(tmp_path, engine):
    now = 100
    online = True
    attempts = []
    accepted = []

    def serve(request):
        if request.method == "POST":
            attempts.append(request.content)
            if not online:
                raise httpx.ConnectError("Mock refused connection before sending", request=request)
            accepted.append(request.content)
            return httpx.Response(200, json={"data": {"task_id": "first"}})
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "yue2"}]})
        assert request.url.path == "/v1/stats"
        return httpx.Response(200, json={"data": {"queue_size": 0}})

    health = Health(clock=lambda: now, monotonic=lambda: now)
    async with ServiceClient(health, transport=httpx.MockTransport(serve)) as http:
        url = "http://generator.test"
        if engine == "ace_step":
            generator = AceStep(http, url, "test")
            probe = lambda: check_endpoint(http, url + "/v1/stats", "test", "ace")
        else:
            generator = Yue2(http, url)
            probe = generator.health
        health.configure("ace", probe, "Missing generator")
        queue = Queue(tmp_path, None, can_submit=health.can_submit)
        queue.configure_engine(engine, generator)
        assert await health.generation_available()
        queue.enqueue("first", "Первая", BRIEF)
        queue.enqueue("second", "Вторая", BRIEF)
        online = False
        await queue._step()
        first, second = queue.state()
        assert first["status"] == second["status"] == "queued"
        assert first["position"] == 1 and second["position"] == 2
        assert first["elapsed_seconds"] is None and not queue.uncertain()
        assert health.services["ace"].failures == 1
        await queue._step()
        assert len(attempts) == 1 and not accepted

        online = True
        now += 16
        assert await health.generation_available()
        await queue._step()
        first, second = queue.state()
        assert first["status"] == "running" and first["error"] is None and second["status"] == "queued"
        assert len(accepted) == 1 and attempts == accepted * 2
    await health.close()
