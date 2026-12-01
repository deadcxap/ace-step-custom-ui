"""Persistent FIFO for a single ACE-Step generator."""

import asyncio
import fcntl
import json
import logging
import math
import re
import shutil
import sqlite3
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path

from mutagen import MutagenError
from mutagen.mp3 import MPEGInfo

from app.briefs import EditableBrief
from app.clients.ace_step import AceError, AceStep, SubmissionUncertain, generation_payload


ACTIVE = "('running', 'timed_out', 'finishing')"
TIMEOUT = "Генерация длится больше 3 минут. Проверьте ACE-Step. Следующая заявка ждёт."
EXPIRED = "Генерация превысила лимит в 3 минуты."
LOST = "Нет подтверждения отправки. Проверяем, свободен ли генератор."
RESTORE_CONFIGURATION = "Восстановите прежние настройки ACE-Step для активной заявки."
logger = logging.getLogger("uvicorn.error.panel.queue")


def _job_id(row: sqlite3.Row) -> str:
    # Draft IDs are generated locally. Fall back to the numeric queue ID for older records.
    return row["id"] if re.fullmatch(r"[0-9a-f]{32}", row["id"]) else f"queue-{row['seq']}"


def _mp3_seconds(path: Path) -> float | None:
    try:
        with path.open("rb") as stream:
            duration = MPEGInfo(stream).length
    except (OSError, MutagenError, ValueError):
        return None
    return duration if math.isfinite(duration) and duration > 0 else None


class Queue:
    def __init__(self, data_dir: Path, ace: AceStep | None, poll_interval: float = 2.5, deadline: float = 180,
                 *, account_exists: Callable[[str], bool] | None = None):
        self.root = Path(data_dir)
        self.tracks = self.root / "tracks"
        self.clips = self.root / "queue-clips"
        self.tracks.mkdir(parents=True, exist_ok=True)
        self.clips.mkdir(exist_ok=True)
        self.ace = ace
        self.account_exists = account_exists
        self.poll_interval = poll_interval
        self.deadline = deadline
        with self._db() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL,
                    request TEXT NOT NULL, brief TEXT NOT NULL, clip TEXT,
                    status TEXT NOT NULL, stage TEXT NOT NULL, error TEXT, progress INTEGER,
                    created_at REAL NOT NULL, submitted_at REAL, ready_at REAL, last_update REAL,
                    remote_id TEXT, audio_route TEXT, idle_since REAL, status_since REAL,
                    payload TEXT, usage TEXT, duration_seconds REAL, instrumental INTEGER NOT NULL DEFAULT 0
                )
            """)
            columns = {column["name"] for column in db.execute("PRAGMA table_info(jobs)")}
            if "ace_config" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN ace_config TEXT")
            if "owner" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN owner TEXT NOT NULL DEFAULT 'admin'")
            db.execute("CREATE INDEX IF NOT EXISTS jobs_by_owner ON jobs(owner, seq)")
            if "status_since" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN status_since REAL")
                db.execute(f"""UPDATE jobs SET status_since=COALESCE(last_update, submitted_at, created_at)
                               WHERE status IN {ACTIVE}""")
            if "payload" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN payload TEXT")
                # Earlier releases sent these fields directly from the approved brief.
                for row in db.execute("SELECT seq, brief FROM jobs WHERE status != 'removed'"):
                    try:
                        payload = generation_payload(json.loads(row["brief"]))
                    except (TypeError, ValueError):
                        continue
                    db.execute("UPDATE jobs SET payload=? WHERE seq=?",
                               (json.dumps(payload, ensure_ascii=False), row["seq"]))
            if "usage" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN usage TEXT")
            if "duration_seconds" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN duration_seconds REAL")
            if "instrumental" not in columns:
                db.execute("ALTER TABLE jobs ADD COLUMN instrumental INTEGER NOT NULL DEFAULT 0")
            db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS single_active ON jobs((1)) WHERE status IN {ACTIVE}")

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.root / "queue.sqlite3", timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def enqueue(self, draft_id: str, request: str, brief: dict, reference: Path | None = None,
                *, usage: dict | None = None, owner: str = "admin") -> str:
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM jobs WHERE id=? AND owner=?", (draft_id, owner)).fetchone():
                return draft_id
            payload = generation_payload(brief)
            row = db.execute("""
                INSERT INTO jobs(id, owner, request, brief, payload, usage, created_at, instrumental, status, stage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', 'В очереди') RETURNING seq, id
            """, (draft_id, owner, request, json.dumps(brief, ensure_ascii=False),
                  json.dumps(payload, ensure_ascii=False), json.dumps(usage) if usage is not None else None,
                  time.time(), brief.get("instrumental", False))).fetchone()
            if reference is not None:
                suffix = reference.suffix.lower()
                if not (suffix[1:].isalnum() and len(suffix) <= 8):
                    suffix = ".audio"
                clip = self.clips / f"{row['seq']}{suffix}"
                try:
                    shutil.copyfile(reference, clip)
                except OSError as exc:
                    clip.unlink(missing_ok=True)
                    raise ValueError("Не удалось приложить аудиореференс.") from exc
                db.execute("UPDATE jobs SET clip=? WHERE id=?", (clip.name, draft_id))
        logger.info("job=%s Заявка добавлена в очередь", _job_id(row))
        return draft_id

    @staticmethod
    def _metrics(row: sqlite3.Row) -> dict:
        finished = row["status_since"] if row["status"] == "failed" else row["ready_at"]
        started = row["submitted_at"]
        return {
            "elapsed_seconds": max(0, finished - started) if finished is not None and started is not None else None,
            "duration_seconds": row["duration_seconds"],
            "usage": json.loads(row["usage"]) if row["usage"] is not None else None,
        }

    def consumed_ids(self) -> list[str]:
        with self._db() as db:
            return [row[0] for row in db.execute("SELECT id FROM jobs")]

    def state(self, owner: str = "admin") -> list[dict]:
        with self._db() as db:
            rows = db.execute("""
                SELECT id, request, status, stage, error, progress, created_at, ready_at,
                       last_update, status_since, submitted_at, duration_seconds, usage, instrumental
                FROM jobs WHERE owner=? AND status != 'removed' ORDER BY seq
            """, (owner,)).fetchall()
        jobs = []
        waiting = 0
        now = time.time()
        for row in rows:
            job = dict(row)
            job["instrumental"] = bool(row["instrumental"])
            job.update(self._metrics(row))
            since = job.pop("status_since")
            submitted = job.pop("submitted_at")
            if job["status"] in {"running", "timed_out"} and submitted is not None:
                deadline = submitted + self.deadline
                if now >= deadline and row["error"] != RESTORE_CONFIGURATION:
                    # Keep the warning timely even during a pending network request.
                    job.update(status="timed_out", stage=TIMEOUT, error=TIMEOUT, progress=None)
                    since = deadline
            if self.ace is None and job["status"] in {"running", "timed_out", "finishing"}:
                job.update(stage=RESTORE_CONFIGURATION, error=RESTORE_CONFIGURATION, progress=None)
            job["last_response_seconds"] = None
            if job["status"] in {"running", "timed_out", "finishing"} and since is not None and now - since > 30:
                if job["last_update"] is not None:
                    job["last_response_seconds"] = max(0, int(now - job["last_update"]))
            if job["status"] == "finishing":
                job["status"] = "running"
            job["position"] = None
            if job["status"] == "queued":
                if self.ace is None:
                    job["stage"] = "Ожидаем настройки ACE-Step"
                waiting += 1
                job["position"] = waiting
            job["deletable"] = job["status"] in {"ready", "failed"}
            jobs.append(job)
        return jobs

    def _measure_stored_track(self, seq: int) -> None:
        with self._db() as db:
            missing = db.execute("SELECT 1 FROM jobs WHERE seq=? AND status='ready' AND duration_seconds IS NULL",
                                 (seq,)).fetchone()
        if not missing:
            return
        seconds = _mp3_seconds(self.tracks / f"{seq}.mp3")
        if seconds is not None:
            with self._db() as db:
                db.execute("UPDATE jobs SET duration_seconds=? WHERE seq=? AND status='ready' AND duration_seconds IS NULL",
                           (seconds, seq))

    async def history_detail(self, job_id: str, owner: str = "admin") -> dict | None:
        with self._db() as db:
            row = db.execute("""
                SELECT seq, payload, clip, status, ready_at, status_since, submitted_at, duration_seconds, usage, instrumental
                FROM jobs WHERE id=? AND owner=? AND status != 'removed'
            """, (job_id, owner)).fetchone()
        if row is None:
            return None
        detail = self._metrics(row)
        if row["status"] == "ready" and detail["duration_seconds"] is None:
            await asyncio.to_thread(self._measure_stored_track, row["seq"])
            with self._db() as db:
                current = db.execute("SELECT duration_seconds FROM jobs WHERE seq=? AND status='ready'",
                                     (row["seq"],)).fetchone()
            if current is None:
                return None
            detail["duration_seconds"] = current["duration_seconds"]
        payload = json.loads(row["payload"]) if row["payload"] is not None else None
        return {**detail, "payload": payload, "has_reference": row["clip"] is not None,
                "instrumental": bool(row["instrumental"])}

    @contextmanager
    def variant_source(self, job_id: str, owner: str = "admin"):
        """Open the clip under the job lock, then let deletes and generation proceed."""
        with ExitStack() as files:
            clip = None
            with self._db() as db:
                db.execute("BEGIN IMMEDIATE")
                row = db.execute("SELECT request, brief, clip FROM jobs WHERE id=? AND owner=? AND status != 'removed'",
                                 (job_id, owner)).fetchone()
                if row is not None and row["clip"]:
                    try:
                        clip = files.enter_context((self.clips / row["clip"]).open("rb"))
                    except FileNotFoundError:
                        # A completed v1.0 job can retain only the name of its reference.
                        pass
                    except OSError as exc:
                        raise ValueError("Не удалось открыть сохранённый аудиореференс.") from exc
            if row is None:
                yield None
                return
            try:
                brief = EditableBrief.model_validate_json(row["brief"]).model_dump()
            except ValueError:
                raise ValueError("Не удалось восстановить поля утверждённого черновика.") from None
            yield row["request"], brief, clip, bool(row["clip"] and clip is None)

    def media(self, job_id: str, owner: str = "admin") -> Path | None:
        with self._db() as db:
            row = db.execute("SELECT seq FROM jobs WHERE id=? AND owner=? AND status='ready'", (job_id, owner)).fetchone()
        if row:
            path = self.tracks / f"{row['seq']}.mp3"
            if path.is_file():
                return path
        return None

    def withdraw(self, job_id: str, owner: str = "admin") -> None:
        self._remove(("queued",), job_id, owner)

    def delete(self, job_id: str, owner: str = "admin") -> None:
        self._remove(("ready", "failed"), job_id, owner)

    def clear_history(self, owner: str = "admin") -> None:
        self._remove(("ready", "failed"), None, owner)

    def _remove(self, statuses: tuple[str, ...], job_id: str | None, owner: str) -> None:
        filters = "owner=? AND status IN (" + ", ".join("?" for _ in statuses) + ")"
        params = [owner, *statuses]
        if job_id is not None:
            filters += " AND id=?"
            params.append(job_id)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(f"SELECT id, seq, clip FROM jobs WHERE {filters}", params).fetchall()
            if not rows and job_id is not None:
                raise ValueError("Эту заявку уже нельзя удалить или снять с очереди.")
            # Keep only a tombstone so a delayed second approval cannot resubmit.
            db.execute(f"""
                UPDATE jobs SET status='removed', request='', brief='', stage='', remote_id=NULL,
                    audio_route=NULL, error=NULL, payload=NULL, usage=NULL, duration_seconds=NULL, clip=NULL, instrumental=0
                    WHERE {filters}
            """, params)
        for row in rows:
            self._delete_files(row)
        if job_id is None:
            logger.info("История очищена, удалено записей: %d", len(rows))
        else:
            event = "Заявка снята с очереди" if statuses == ("queued",) else "Запись удалена из истории"
            logger.info("job=%s %s", _job_id(rows[0]), event)

    def _delete_files(self, row: sqlite3.Row) -> None:
        (self.tracks / f"{row['seq']}.mp3").unlink(missing_ok=True)
        if row["clip"]:
            (self.clips / row["clip"]).unlink(missing_ok=True)

    def _recover_files(self) -> None:
        # Files can outlive their SQL transaction if the process is killed.
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            live_clips = {r[0] for r in db.execute("""
                SELECT clip FROM jobs WHERE clip IS NOT NULL AND status != 'removed'
            """)}
            for clip in self.clips.iterdir():
                if clip.stem.isdecimal() and clip.name not in live_clips:
                    clip.unlink(missing_ok=True)
            for row in db.execute("SELECT seq FROM jobs WHERE status='removed'"):
                (self.tracks / f"{row['seq']}.mp3").unlink(missing_ok=True)
        for directory in self.tracks.glob(".encoding-*"):
            if directory.is_dir() and not directory.is_symlink():
                shutil.rmtree(directory)

    def active_configuration(self) -> sqlite3.Row | None:
        with self._db() as db:
            return db.execute(f"SELECT ace_config FROM jobs WHERE status IN {ACTIVE}").fetchone()

    def _next(self) -> tuple[sqlite3.Row | None, bool]:
        configuration = getattr(self.ace, "configuration_id", None)
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            current = db.execute(f"SELECT * FROM jobs WHERE status IN {ACTIVE}").fetchone()
            if current:
                if current["ace_config"] is None and configuration:
                    db.execute("UPDATE jobs SET ace_config=? WHERE seq=?", (configuration, current["seq"]))
                return current, False
            # Commit the submission intent before sending a non-idempotent POST.
            now = time.time()
            row = db.execute("""
                UPDATE jobs SET status='running', stage='Отправляем в ACE-Step', submitted_at=?, status_since=?, ace_config=?
                WHERE seq=(SELECT MIN(seq) FROM jobs WHERE status='queued') RETURNING *
            """, (now, now, configuration)).fetchone()
            if row and self.account_exists and not self.account_exists(row["owner"]):
                # Deleting an account withdraws its waiting work even across a restart.
                db.execute("""UPDATE jobs SET status='failed', stage='Ошибка', submitted_at=NULL,
                              error='Учётная запись удалена до начала генерации.' WHERE seq=?""", (row["seq"],))
                logger.info("job=%s Снята заявка удалённой студии", _job_id(row))
                return None, False
            return row, row is not None

    def _update(self, row: sqlite3.Row, **values) -> None:
        if any(key in values and values[key] != row[key] for key in ("status", "stage", "progress")):
            values["status_since"] = time.time()
        assignments = ", ".join(f"{key}=?" for key in values)
        with self._db() as db:
            db.execute(f"UPDATE jobs SET {assignments} WHERE seq=?", (*values.values(), row["seq"]))
        # AceStep.query translates upstream stages before the queue sees them.
        if "status" not in values and "stage" in values and values["stage"] != row["stage"]:
            level = logging.WARNING if values.get("error") else logging.INFO
            logger.log(level, "job=%s %s", _job_id(row), values["stage"])

    def _timeout(self, row: sqlite3.Row) -> None:
        self._update(row, status="timed_out", stage=TIMEOUT, error=TIMEOUT, progress=None)
        logger.warning("job=%s Истекло время ожидания ACE-Step (%.1f с), очередь ждёт",
                       _job_id(row), self.deadline)

    def _ended(self, row: sqlite3.Row, error: str | None = None, *, duration_seconds: float | None = None) -> None:
        now = time.time()
        self._update(row, status="failed" if error else "ready",
                     stage="Ошибка" if error else "Готово", progress=None if error else 100,
                     error=error, ready_at=None if error else now, audio_route=None, remote_id=None,
                     duration_seconds=duration_seconds)
        started = row["submitted_at"]
        timing = f" за {max(0, now - started):.1f} с" if started is not None else ""
        if error:
            logger.error("job=%s Заявка завершилась ошибкой%s. %s", _job_id(row), timing, error)
        else:
            logger.info("job=%s MP3 готов%s", _job_id(row), timing)

    async def _reconcile(self, row: sqlite3.Row, reason: str) -> None:
        # Two consecutive idle observations avoid releasing the slot on a brief
        # transition between the upstream queue and its worker.
        try:
            idle = await self.ace.idle()
        except AceError:
            idle = False
        now = time.time()
        if idle and row["idle_since"] is not None and now - row["idle_since"] >= self.poll_interval:
            self._ended(row, reason)
        else:
            first_idle = row["idle_since"] if row["idle_since"] is not None else now
            self._update(row, idle_since=first_idle if idle else None)

    async def _poll(self, row: sqlite3.Row) -> None:
        expired = row["status"] == "timed_out" or time.time() - row["submitted_at"] >= self.deadline
        if expired and row["status"] != "timed_out":
            self._timeout(row)
        if not row["remote_id"]:
            if not expired:
                self._update(row, stage=LOST, error=LOST)
            await self._reconcile(row, EXPIRED if expired else "Не удалось подтвердить отправку в ACE-Step.")
            return
        try:
            update = await self.ace.query(row["remote_id"])
        except AceError as exc:
            if expired:
                await self._reconcile(row, EXPIRED)
            else:
                self._update(row, stage=str(exc), error=str(exc), progress=None)
            return
        now = time.time()
        if update.status == 2:
            self._ended(row, "ACE-Step сообщил об ошибке генерации.")
        elif update.status == 1:
            self._update(row, status="finishing", stage="Подготавливаем файл", progress=99,
                         audio_route=update.file, error=None, last_update=now)
            logger.info("job=%s ACE-Step закончил генерацию, подготавливаем MP3", _job_id(row))
        elif expired or now - row["submitted_at"] >= self.deadline:
            if not expired:
                self._timeout(row)
            self._update(row, last_update=now)
            await self._reconcile(row, EXPIRED)
        else:
            self._update(row, progress=update.progress, stage=update.stage, error=None, last_update=now)

    async def _step(self) -> None:
        if self.ace is None:
            return
        row, fresh = self._next()
        if row is None:
            return
        if row["ace_config"] and row["ace_config"] != getattr(self.ace, "configuration_id", None):
            if row["error"] != RESTORE_CONFIGURATION:
                self._update(row, stage=RESTORE_CONFIGURATION, error=RESTORE_CONFIGURATION, progress=None)
            return
        if fresh:
            try:
                if row["payload"] is None:
                    raise AceError("Не удалось восстановить параметры сохранённой заявки.")
                clip = self.clips / row["clip"] if row["clip"] else None
                logger.info("job=%s Отправляем заявку в ACE-Step", _job_id(row))
                async with asyncio.timeout(self.deadline):
                    remote_id = await self.ace.submit_payload(json.loads(row["payload"]), clip)
                self._update(row, remote_id=remote_id, stage="Задание принято", last_update=time.time())
            except TimeoutError:
                # The POST may have reached ACE. Keep the slot until it is confirmed idle.
                self._timeout(row)
            except SubmissionUncertain as exc:
                self._update(row, stage=str(exc), error=str(exc))
            except (AceError, ValueError, OSError) as exc:
                error = str(exc) if isinstance(exc, AceError) else "Не удалось отправить заявку в ACE-Step."
                self._ended(row, error)
        elif row["status"] == "finishing":
            destination = self.tracks / f"{row['seq']}.mp3"
            try:
                if not destination.is_file():
                    await self.ace.save_audio(row["audio_route"], destination)
                seconds = await asyncio.to_thread(_mp3_seconds, destination)
                self._ended(row, duration_seconds=seconds)
            except (AceError, OSError, TimeoutError) as exc:
                error = str(exc) if isinstance(exc, AceError) else "Не удалось сохранить трек."
                self._ended(row, error)
        else:
            await self._poll(row)

    async def run(self) -> None:
        # An overlapping application restart must not create two submitters.
        with (self.root / "queue.lock").open("a") as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    await asyncio.sleep(self.poll_interval)
            self._recover_files()
            with self._db() as db:
                active = db.execute(f"SELECT seq, id FROM jobs WHERE status IN {ACTIVE}").fetchone()
                if active:
                    logger.info("job=%s Возобновляем обработку сохранённой заявки", _job_id(active))
                missing_durations = [r[0] for r in db.execute(
                    "SELECT seq FROM jobs WHERE status='ready' AND duration_seconds IS NULL ORDER BY seq"
                )]
            # Fill older tracks newest first, one header between normal queue ticks.
            while True:
                await self._step()
                if missing_durations:
                    await asyncio.to_thread(self._measure_stored_track, missing_durations.pop())
                await asyncio.sleep(self.poll_interval)
