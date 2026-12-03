"""Cost estimates use delivered audio and survive deletion of studio history."""

import json

import pytest

from app.queue import Queue


def insert_job(queue, key, *, seconds, result, engine="runware", status="ready", owner="admin"):
    with queue._db() as db:
        return db.execute("""INSERT INTO jobs(id, owner, engine, status, stage, request, brief, created_at,
                                              duration_seconds, runware_result)
                             VALUES(?, ?, ?, ?, '', 'song', '{}', 0, ?, ?) RETURNING *""",
                          (key, owner, engine, status, seconds, result)).fetchone()


def test_existing_paid_history_is_backfilled_once_and_survives_deletion(tmp_path):
    queue = Queue(tmp_path, None)
    with queue._db() as db:
        db.execute("DROP TABLE runware_samples")  # Previous version of the queue.
    insert_job(queue, "short", seconds=30, result='{"cost":0.03}')
    insert_job(queue, "long", seconds=90, result='{"cost":0.05}', owner="artist")
    insert_job(queue, "local", seconds=100, result='{"cost":1}', engine="ace_step")
    insert_job(queue, "unavailable", seconds=100, result='{"cost":1}', status="failed")
    insert_job(queue, "unknown", seconds=60, result='{"seed":5}')
    insert_job(queue, "damaged", seconds=60, result="bad metadata")
    insert_job(queue, "boolean", seconds=60, result='{"cost":true}')
    insert_job(queue, "negative", seconds=60, result='{"cost":-1}')
    insert_job(queue, "out-of-range", seconds=60, result=json.dumps({"cost": 10**400}))
    insert_job(queue, "no-audio", seconds=0, result='{"cost":0.3}')
    upgraded = Queue(tmp_path, None)
    expected = {"tracks": 2, "duration_seconds": 120, "cost_usd": 0.08, "cost_per_minute_usd": 0.04}
    assert upgraded.runware_statistics() == pytest.approx(expected)

    upgraded.delete("short")
    upgraded.clear_history("artist")
    assert upgraded.runware_statistics() == pytest.approx(expected)
    assert Queue(tmp_path, None).runware_statistics() == pytest.approx(expected)


def test_completion_and_late_measurement_are_each_recorded_once(tmp_path, monkeypatch):
    queue = Queue(tmp_path, None)
    assert queue.runware_statistics() == {
        "tracks": 0, "duration_seconds": 0, "cost_usd": 0, "cost_per_minute_usd": None,
    }
    paid = insert_job(queue, "paid", status="finishing", seconds=None, result='{"cost":0.06}')
    queue._ended(paid, duration_seconds=90)
    queue._ended(paid, duration_seconds=90)
    free = insert_job(queue, "free", seconds=None, result='{"cost":0}')
    monkeypatch.setattr(queue, "measure", lambda path: 30)
    queue._measure_stored_track(free["seq"])
    queue._measure_stored_track(free["seq"])
    queue.clear_history()
    expected = {"tracks": 2, "duration_seconds": 120, "cost_usd": 0.06, "cost_per_minute_usd": 0.03}
    assert Queue(tmp_path, None).runware_statistics() == pytest.approx(expected)
