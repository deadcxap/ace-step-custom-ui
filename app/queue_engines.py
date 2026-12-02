"""Engine-specific generation and recovery for the single GPU worker."""

import asyncio
import json
import logging
import re
import sqlite3

from app.clients.ace_step import AceError, AceOffline, SubmissionUncertain, generation_payload
from app.clients.yue2 import Yue2, YueError, YueOffline, YueUncertain


TIMEOUT = "Генерация длится больше 3 минут. Проверьте ACE-Step. Следующая заявка ждёт."
EXPIRED = "Генерация превысила лимит в 3 минуты."
LOST = "Нет подтверждения отправки. Проверяем, свободен ли генератор."
RESTORE_CONFIGURATION = "Восстановите прежние настройки ACE-Step для активной заявки."
YUE_UNCERTAIN = "Результат YuE2 не получен. Очередь ждёт подтверждения администратора, что генератор свободен."
logger = logging.getLogger("uvicorn.error.panel.queue")


def _job_id(row: sqlite3.Row) -> str:
    # Draft IDs are generated locally. Fall back to the numeric queue ID for older records.
    return row["id"] if re.fullmatch(r"[0-9a-f]{32}", row["id"]) else f"queue-{row['seq']}"


class AceGeneration:
    name = "ace_step"

    def __init__(self, queue, client):
        self.queue = queue
        self.client = client

    def payload(self, brief, *, abc, seed):
        if abc is not None:
            raise ValueError("Партитура YuE2 доступна только при выборе YuE2.")
        return generation_payload(brief)

    def _timeout(self, row: sqlite3.Row) -> None:
        self.queue._update(row, status="timed_out", stage=TIMEOUT, error=TIMEOUT, progress=None)
        logger.warning("job=%s Истекло время ожидания ACE-Step (%.1f с), очередь ждёт",
                       _job_id(row), self.queue.deadline)

    async def _reconcile(self, row: sqlite3.Row, reason: str) -> None:
        # Two consecutive idle observations avoid releasing the slot on a brief
        # transition between the upstream queue and its worker.
        try:
            idle = await self.client.idle()
        except AceError:
            idle = False
        now = self.queue.now()
        if idle and row["idle_since"] is not None and now - row["idle_since"] >= self.queue.poll_interval:
            self.queue._ended(row, reason)
        else:
            first_idle = row["idle_since"] if row["idle_since"] is not None else now
            self.queue._update(row, idle_since=first_idle if idle else None)

    async def _poll(self, row: sqlite3.Row) -> None:
        expired = row["status"] == "timed_out" or self.queue.now() - row["submitted_at"] >= self.queue.deadline
        if expired and row["status"] != "timed_out":
            self._timeout(row)
        if not row["remote_id"]:
            if not expired:
                self.queue._update(row, stage=LOST, error=LOST)
            await self._reconcile(row, EXPIRED if expired else "Не удалось подтвердить отправку в ACE-Step.")
            return
        try:
            update = await self.client.query(row["remote_id"])
        except AceError as exc:
            if expired:
                await self._reconcile(row, EXPIRED)
            else:
                self.queue._update(row, stage=str(exc), error=str(exc), progress=None)
            return
        now = self.queue.now()
        if update.status == 2:
            self.queue._ended(row, "ACE-Step сообщил об ошибке генерации.")
        elif update.status == 1:
            self.queue._update(row, status="finishing", stage="Подготавливаем файл", progress=99,
                               audio_route=update.file, error=None, last_update=now)
            logger.info("job=%s ACE-Step закончил генерацию, подготавливаем MP3", _job_id(row))
        elif expired or now - row["submitted_at"] >= self.queue.deadline:
            if not expired:
                self._timeout(row)
            self.queue._update(row, last_update=now)
            await self._reconcile(row, EXPIRED)
        else:
            self.queue._update(row, progress=update.progress, stage=update.stage, error=None, last_update=now)

    async def advance(self, row, fresh):
        if fresh:
            try:
                if row["payload"] is None:
                    raise AceError("Не удалось восстановить параметры сохранённой заявки.")
                clip = self.queue.clips / row["clip"] if row["clip"] else None
                logger.info("job=%s Отправляем заявку в ACE-Step", _job_id(row))
                async with asyncio.timeout(self.queue.deadline):
                    remote_id = await self.client.submit_payload(json.loads(row["payload"]), clip)
                self.queue._update(row, remote_id=remote_id, stage="Задание принято", last_update=self.queue.now())
            except TimeoutError:
                # The POST may have reached ACE. Keep the slot until it is confirmed idle.
                self._timeout(row)
            except SubmissionUncertain as exc:
                self.queue._update(row, stage=str(exc), error=str(exc))
            except AceOffline as exc:
                self.queue._wait_for_connection(row, str(exc))
            except (AceError, ValueError, OSError) as exc:
                error = str(exc) if isinstance(exc, AceError) else "Не удалось отправить заявку в ACE-Step."
                self.queue._ended(row, error)
        elif row["status"] == "finishing":
            destination = self.queue.tracks / f"{row['seq']}.mp3"
            try:
                if not destination.is_file():
                    await self.client.save_audio(row["audio_route"], destination)
                seconds = await asyncio.to_thread(self.queue.measure, destination)
                self.queue._ended(row, duration_seconds=seconds)
            except (AceError, OSError, TimeoutError) as exc:
                error = str(exc) if isinstance(exc, AceError) else "Не удалось сохранить трек."
                self.queue._ended(row, error)
        else:
            await self._poll(row)


class YueGeneration:
    name = "yue2"

    def __init__(self, queue, client):
        self.queue = queue
        self.client = client

    def payload(self, brief, *, abc, seed):
        if self.client is None:
            raise ValueError("Укажите адрес YuE2 в глобальных настройках.")
        return self.client.payload(brief, abc=abc, seed=seed)

    def interrupted(self, row):
        self.queue._update(row, status="uncertain", stage=YUE_UNCERTAIN, error=YUE_UNCERTAIN, progress=None)
        logger.warning("job=%s Результат YuE2 неизвестен, очередь приостановлена", _job_id(row))

    @staticmethod
    def _saved_payload(row):
        try:
            payload = json.loads(row["payload"])
            if isinstance(payload["request"]["options"], dict):
                return payload
        except (TypeError, KeyError, ValueError):
            pass
        raise YueError("Не удалось восстановить параметры сохранённой заявки.")

    async def advance(self, row, fresh):
        seq = row["seq"]
        response = self.queue.staging / f"{seq}.json"
        if fresh:
            logger.info("job=%s Отправляем заявку в YuE2", _job_id(row))
            try:
                await self.client.generate(self._saved_payload(row), response)
            except asyncio.CancelledError:
                if not response.is_file():
                    self.interrupted(row)
                raise
            except (YueUncertain, TimeoutError, OSError):
                if not response.is_file():
                    self.interrupted(row)
                    return
            except YueOffline as exc:
                self.queue._wait_for_connection(row, str(exc))
                return
            except YueError as exc:
                self.queue._ended(row, str(exc))
                return
        if not response.is_file():
            if row["status"] == "finishing":
                self.queue._ended(row, "Не найден сохранённый ответ YuE2.")
            else:
                # A previous worker persisted its intent, but left no complete HTTP response.
                self.interrupted(row)
            return
        if row["status"] != "finishing":
            self.queue._update(row, status="finishing", stage="Сохраняем FLAC и партитуру", error=None)
            return
        flac = self.queue.tracks / f"{seq}.flac"
        score = self.queue.tracks / f"{seq}.abc"
        try:
            # YuE2 does not echo the supplied score on every render. The job snapshot
            # keeps the exact approved edits even when encoding resumes after a restart.
            options = self._saved_payload(row)["request"]["options"]
            encode = self.client.finish if self.client is not None else Yue2.finish
            if "abc" in options:
                duration = await encode(response, flac, score, supplied_score=options["abc"])
            else:
                duration = await encode(response, flac, score)
        except (YueError, OSError, TimeoutError) as exc:
            self.queue._ended(row, str(exc) if isinstance(exc, YueError) else "Не удалось сохранить трек YuE2.")
            flac.unlink(missing_ok=True)
            score.unlink(missing_ok=True)
        else:
            self.queue._ended(row, duration_seconds=duration)
        response.unlink(missing_ok=True)
