"""HTTP client for the standalone ACE-Step API."""

import asyncio
import hashlib
import json
import math
import mimetypes
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx
from pydantic import ValidationError

from app.briefs import Brief


class AceError(Exception):
    """An error with a user-facing message that contains no upstream details."""


class AceOffline(AceError):
    """The client could not connect, so submitting again will not duplicate this task."""


class SubmissionUncertain(AceError):
    """The server may have received the POST. Do not retry it."""


@dataclass(frozen=True)
class JobUpdate:
    status: int
    stage: str = ""
    progress: int | None = None
    file: str | None = None


STAGES = (
    ("cot metadata", "Подготавливаем музыкальные параметры"),
    ("audio codes", "Создаём аудиокоды"),
    ("preparing inputs", "Подготавливаем данные для генерации"),
    ("generating music", "Генерируем музыку"),
    ("decoding audio", "Декодируем аудио"),
    ("preparing audio data", "Подготавливаем файл"),
    ("queued", "Ожидаем генератор"),
)
BAD_RESPONSE = "ACE-Step вернул некорректный ответ."
DISCONNECTED = "Нет связи с ACE-Step. Проверьте генератор."
UNCERTAIN = "Подтверждение от ACE-Step не получено. Проверяем, свободен ли генератор."


def generation_payload(brief: dict) -> dict:
    try:
        approved = Brief.model_validate(brief)
    except ValidationError:
        raise ValueError("Проверьте поля черновика перед отправкой.") from None
    payload = {
        "prompt": approved.style,
        "lyrics": "[Instrumental]" if approved.instrumental else approved.lyrics,
        "bpm": approved.bpm,
        "vocal_language": "unknown" if approved.instrumental else approved.language,
        "time_signature": approved.time,
        "thinking": True,
        "use_cot_caption": False,
        "batch_size": 1,
        "audio_format": "flac",
    }
    if approved.instrumental:
        payload["use_cot_language"] = False
    if approved.duration is not None:
        payload["audio_duration"] = approved.duration
    return payload


def _data(response: httpx.Response):
    try:
        envelope = response.json()
        if not isinstance(envelope, dict) or envelope.get("code", 200) != 200:
            raise AceError(BAD_RESPONSE)
        return envelope["data"]
    except (KeyError, ValueError) as exc:
        raise AceError(BAD_RESPONSE) from exc


def _audio_route(value: str) -> str:
    if not isinstance(value, str) or not value.startswith("/v1/audio?") or not value.isascii():
        raise AceError(BAD_RESPONSE)
    if any(ord(character) <= 32 or ord(character) == 127 for character in value):
        raise AceError(BAD_RESPONSE)
    parts = urlsplit(value)
    if parts.path != "/v1/audio" or parts.scheme or parts.netloc or parts.fragment or not parts.query:
        raise AceError("ACE-Step вернул некорректную ссылку на аудио.")
    return value


class AceStep:
    @staticmethod
    def endpoint_id(url: str) -> str:
        # Store only a fingerprint in the queue. Credentials may rotate on the same server.
        return hashlib.sha256(str(httpx.URL(url)).rstrip("/").encode()).hexdigest()

    def __init__(self, http: httpx.AsyncClient, base_url: str, api_key: str):
        self.http = http
        self.base = base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {api_key}"}
        self.configuration_id = self.endpoint_id(base_url)

    async def submit(self, brief: dict, reference: Path | None) -> str:
        return await self.submit_payload(generation_payload(brief), reference)

    async def submit_payload(self, payload: dict, reference: Path | None) -> str:
        options = dict(headers=self.headers, follow_redirects=False, timeout=12)
        url = self.base + "/release_task"
        try:
            if reference is None:
                response = await self.http.post(url, json=payload, **options)
            else:
                fields = {key: str(value).lower() if isinstance(value, bool) else str(value)
                          for key, value in payload.items()}
                mime = mimetypes.guess_type(reference.name)[0] or "application/octet-stream"
                with reference.open("rb") as audio:
                    files = {"reference_audio": ("reference" + reference.suffix, audio, mime)}
                    response = await self.http.post(url, data=fields, files=files, **options)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise AceOffline(DISCONNECTED) from exc
        except httpx.HTTPError as exc:
            raise SubmissionUncertain(UNCERTAIN) from exc
        if 400 <= response.status_code < 500 and response.status_code != 408:
            raise AceError(f"ACE-Step отклонил заявку (HTTP {response.status_code}).")
        try:
            response.raise_for_status()
            data = _data(response)
            task_id = data.get("task_id") if isinstance(data, dict) else None
            if not isinstance(task_id, str) or not task_id:
                raise AceError(BAD_RESPONSE)
        except (httpx.HTTPStatusError, AceError) as exc:
            raise SubmissionUncertain(UNCERTAIN) from exc
        return task_id

    async def _read(self, method: str, path: str, **options):
        try:
            # Bound the whole poll, including responses delivered a few bytes at a time.
            async with asyncio.timeout(6):
                response = await self.http.request(method, self.base + path, headers=self.headers,
                                                   follow_redirects=False, timeout=6, **options)
                response.raise_for_status()
        except (httpx.HTTPError, TimeoutError) as exc:
            raise AceError(DISCONNECTED) from exc
        return _data(response)

    async def query(self, task_id: str) -> JobUpdate:
        data = await self._read("POST", "/query_result", json={"task_id_list": [task_id]})
        try:
            item = data[0]
            if item["task_id"] != task_id:
                raise AceError(BAD_RESPONSE)
            status = item["status"]
            if type(status) is not int or status not in (0, 1, 2):
                raise AceError(BAD_RESPONSE)
            if status == 2:
                # ACE marks stale cache entries as failed even while its worker runs.
                # Only this explicit contradiction needs an independent idle check.
                try:
                    cached_status = json.loads(item["result"])[0]["status"]
                except (KeyError, TypeError, IndexError, ValueError):
                    cached_status = None
                if type(cached_status) is int and cached_status == 0:
                    return JobUpdate(0, "Проверяем состояние генератора")
                return JobUpdate(2)
            results = json.loads(item["result"])
            if not isinstance(results, list):
                raise AceError(BAD_RESPONSE)
            result = results[0] if results else {}
            if not isinstance(result, dict):
                raise AceError(BAD_RESPONSE)
            if status == 1:
                return JobUpdate(1, file=_audio_route(result.get("file")))
            stage = str(result.get("stage", "")).lower()
            label = next((label for marker, label in STAGES if marker in stage), "Задание в обработке")
            progress = result.get("progress")
            percent = None
            if type(progress) in (int, float) and math.isfinite(progress) and 0 <= progress <= 1:
                percent = round(100 * progress)
            return JobUpdate(0, label, percent)
        except (KeyError, TypeError, IndexError, ValueError) as exc:
            raise AceError(BAD_RESPONSE) from exc

    async def idle(self) -> bool:
        data = await self._read("GET", "/v1/stats")
        try:
            counts = [data["queue_size"], data["jobs"]["running"], data["jobs"]["queued"]]
        except (KeyError, TypeError) as exc:
            raise AceError(BAD_RESPONSE) from exc
        return all(type(value) is int and value == 0 for value in counts)

    async def save_audio(self, route: str, destination: Path) -> None:
        url = self.base + _audio_route(route)
        with TemporaryDirectory(prefix=".encoding-", dir=destination.parent) as directory:
            source = Path(directory) / "source.flac"
            output = Path(directory) / "encoded.mp3"
            try:
                async with asyncio.timeout(90), self.http.stream(
                    "GET", url, headers=self.headers, follow_redirects=False, timeout=30
                ) as response:
                    response.raise_for_status()
                    with source.open("wb") as stream:
                        async for block in response.aiter_bytes(128 * 1024):
                            stream.write(block)
            except (httpx.HTTPError, TimeoutError) as exc:
                raise AceError("Не удалось скачать трек с ACE-Step.") from exc
            try:
                process = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-nostdin", "-loglevel", "error", "-protocol_whitelist", "file",
                    "-f", "flac", "-i", str(source), "-map", "0:a:0", "-map_metadata", "-1",
                    "-c:a", "libmp3lame", "-b:a", "320k", str(output),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
            except FileNotFoundError as exc:
                raise AceError("Для сохранения трека требуется FFmpeg.") from exc
            try:
                code = await asyncio.wait_for(process.wait(), timeout=120)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            if code != 0 or not output.is_file() or not output.stat().st_size:
                raise AceError("Не удалось подготовить MP3 из ответа ACE-Step.")
            output.replace(destination)
