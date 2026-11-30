import asyncio
from contextlib import suppress
from types import SimpleNamespace

import pytest

import app.queue as queue_module
from app.clients.ace_step import AceError, JobUpdate, SubmissionUncertain
from app.queue import Queue


BRIEF = {"style": "groove metal", "lyrics": "[Verse]\nКот уже проснулся", "time": "4",
         "bpm": 115, "duration": 60, "language": "ru"}


class Generator:
    def __init__(self):
        self.submissions = []
        self.updates = {}
        self.is_idle = False
        self.submit_error = None

    async def submit(self, brief, clip):
        self.submissions.append((brief, clip.read_bytes() if clip else None))
        if self.submit_error:
            raise self.submit_error
        return str(len(self.submissions))

    async def query(self, task_id):
        return self.updates.get(task_id, JobUpdate(0, "Создаём аудиокоды", 50))

    async def idle(self):
        return self.is_idle

    async def save_audio(self, route, dest):
        dest.write_bytes(route.encode())


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.005)


async def test_fifo_duplicate_approval_snapshot_and_restart(tmp_path):
    generator = Generator()
    queue = Queue(tmp_path, generator, poll_interval=0.01)
    reference = tmp_path / "preset.wav"
    reference.write_bytes(b"approved excerpt")
    queue.enqueue("one", "Первая", BRIEF, reference)
    queue.enqueue("one", "Повтор", BRIEF, None)
    queue.enqueue("two", "Вторая", BRIEF, None)
    reference.write_bytes(b"another excerpt")
    assert [job["position"] for job in queue.state()] == [1, 2]
    worker = asyncio.create_task(queue.run())
    try:
        await wait_until(lambda: queue.state()[0]["progress"] == 50)
        assert len(generator.submissions) == 1
        assert queue.state()[0]["stage"] == "Создаём аудиокоды"
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
    resumed = Queue(tmp_path, generator, poll_interval=0.01)
    generator.updates["1"] = JobUpdate(1, file="/v1/audio?path=one")
    generator.updates["2"] = JobUpdate(1, file="/v1/audio?path=two")
    worker = asyncio.create_task(resumed.run())
    try:
        await wait_until(lambda: all(job["status"] == "ready" for job in resumed.state()))
    finally:
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker
    assert generator.submissions == [(BRIEF, b"approved excerpt"), (BRIEF, None)]
    assert resumed.media("one").read_bytes() == b"/v1/audio?path=one"
    assert resumed.media("two").read_bytes() == b"/v1/audio?path=two"
    first_path = resumed.media("one")
    resumed.delete("one")
    assert not first_path.exists()
    resumed.enqueue("one", "Запоздалый повтор", BRIEF, None)
    resumed.enqueue("three", "На потом", BRIEF, None)
    resumed.clear_history()
    assert [job["id"] for job in resumed.state()] == ["three"]
    resumed.withdraw("three")
    assert resumed.state() == []
    assert not list(resumed.clips.iterdir())


async def test_timeout_holds_slot_until_idle(tmp_path, monkeypatch):
    now = 1_000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    queue = Queue(tmp_path, generator)
    queue.enqueue("a", "Первая", BRIEF, None)
    queue.enqueue("b", "Вторая", BRIEF, None)
    now += 300  # Time waiting in the queue must not count.
    await queue._step()
    await queue._step()
    assert queue.state()[0]["status"] == "running"
    now += 181
    await queue._step()
    assert [job["status"] for job in queue.state()] == ["timed_out", "queued"]
    assert "Проверьте ACE-Step" in queue.state()[0]["error"]
    with pytest.raises(ValueError):
        queue.delete("a")
    queue.clear_history()
    assert len(queue.state()) == 2
    generator.is_idle = True
    await queue._step()
    now += 3
    await queue._step()
    await queue._step()
    assert [job["status"] for job in queue.state()] == ["failed", "running"]
    assert len(generator.submissions) == 2


async def test_last_response_visible_only_when_displayed_status_stalls(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    queue = Queue(tmp_path, generator)
    queue.enqueue("song", "Песня", BRIEF)
    await queue._step()
    await queue._step()
    now += 30
    await queue._step()  # The same stage and percentage still count as a response.
    assert queue.state()[0]["last_response_seconds"] is None
    now += 7
    resumed = Queue(tmp_path, generator)
    assert resumed.state()[0]["last_response_seconds"] == 7
    await resumed._step()
    assert resumed.state()[0]["last_response_seconds"] == 0
    generator.updates["1"] = JobUpdate(0, "Создаём аудиокоды", 51)
    await resumed._step()
    assert resumed.state()[0]["last_response_seconds"] is None
    now += 31
    generator.updates["1"] = JobUpdate(0, "Генерируем музыку", 51)
    await resumed._step()
    assert resumed.state()[0]["last_response_seconds"] is None


async def test_running_job_from_older_database_keeps_last_contact(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    queue = Queue(tmp_path, generator)
    queue.enqueue("song", "Песня", BRIEF)
    await queue._step()
    await queue._step()
    with queue._db() as db:
        db.execute("ALTER TABLE jobs DROP COLUMN status_since")
    now += 42
    migrated = Queue(tmp_path, generator)
    assert migrated.state()[0]["last_response_seconds"] == 42
    await migrated._step()
    assert migrated.state()[0]["last_response_seconds"] == 0
    assert len(generator.submissions) == 1


async def test_uncertain_ack_is_not_retried_and_unreachable_is_visible(tmp_path, monkeypatch):
    now = 1000.0
    monkeypatch.setattr(queue_module, "time", SimpleNamespace(time=lambda: now))
    generator = Generator()
    generator.submit_error = SubmissionUncertain("Неизвестен результат отправки.")
    queue = Queue(tmp_path, generator)
    queue.enqueue("a", "Первая", BRIEF, None)
    await queue._step()
    queue = Queue(tmp_path, generator)
    await queue._step()
    assert len(generator.submissions) == 1
    generator.is_idle = True
    await queue._step()
    now += 3
    await queue._step()
    assert queue.state()[0]["status"] == "failed"
    generator.submit_error = AceError("Нет связи с ACE-Step.")
    queue.enqueue("b", "Вторая", BRIEF, None)
    await queue._step()
    assert queue.state()[1]["error"] == "Нет связи с ACE-Step."
