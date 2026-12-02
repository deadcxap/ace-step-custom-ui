"""Client for audio.cpp's synchronous, unauthenticated YuE2 tasks API."""

import asyncio
import base64
import binascii
import hashlib
import json
import os
import re
import secrets
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from mutagen import MutagenError
from mutagen.flac import FLAC

from app.briefs import Brief


MAX_RESPONSE = 256 * 1024 * 1024
MAX_METADATA = 2 * 1024 * 1024
CHUNK = 128 * 1024
AUDIO_FIELD = re.compile(rb'"audio"\s*:\s*"')
BAD_RESPONSE = "YuE2 вернул некорректный ответ."
DISCONNECTED = "Нет связи с YuE2. Проверьте генератор."
UNCERTAIN = "Результат YuE2 не получен. Проверьте генератор перед продолжением очереди."


class YueError(ValueError):
    """The task was refused or its finished local response could not be processed."""


class YueOffline(YueError):
    """The client could not obtain a connection to submit the task."""


class YueUncertain(YueError):
    """A submitted request might still be running on the GPU."""


def _score(data: dict, supplied_score: str | None = None) -> str:
    artifacts = data.get("artifacts") if isinstance(data, dict) else None
    if isinstance(artifacts, dict):
        artifacts = [artifacts]
    if isinstance(artifacts, list):
        for item in artifacts:
            if isinstance(item, dict) and item.get("id") == "score" and isinstance(item.get("payload"), str):
                try:
                    abc = base64.b64decode(item["payload"], validate=True).decode("utf-8")
                except (ValueError, UnicodeError):
                    continue
                if abc.strip():
                    return abc
    # Rendering an existing arrangement can return only the WAV; the approved ABC is durable in the job.
    if supplied_score and supplied_score.strip():
        return supplied_score
    raise YueError("В ответе YuE2 отсутствует читаемая партитура ABC.")


def _extract(response_path: Path, wav: Path, supplied_score: str | None) -> str:
    # The JSON envelope is small apart from one base64 string. Parse the envelope with the
    # standard JSON decoder, but decode that string to disk without materializing it in RAM.
    with response_path.open("rb") as source, wav.open("wb") as audio:
        prefix = source.read(MAX_METADATA)
        match = AUDIO_FIELD.search(prefix)
        if match is None:
            raise YueError("В ответе YuE2 отсутствует WAV.")
        header = prefix[:match.end()]
        source.seek(match.end())
        carry = b""
        slash_escape = b""
        while chunk := source.read(CHUNK):
            value, closing, tail = chunk.partition(b'"')
            # Both '/' and '\/' are legal JSON representations in standard base64.
            value = slash_escape + value
            slash_escape = b""
            if not closing and value.endswith(b"\\"):
                value, slash_escape = value[:-1], b"\\"
            value = carry + value.replace(b"\\/", b"/")
            # Keep '=' padding in the final group so concatenated base64 streams are rejected.
            split = len(value) if closing else max(0, ((len(value) - 4) // 4) * 4)
            if not closing and b"=" in value[:split]:
                raise YueError(BAD_RESPONSE)
            try:
                audio.write(base64.b64decode(value[:split], validate=True))
            except binascii.Error:
                raise YueError(BAD_RESPONSE) from None
            carry = value[split:]
            if closing:
                suffix = tail + source.read(MAX_METADATA + 1)
                if len(header) + len(suffix) > MAX_METADATA:
                    raise YueError("Слишком большой объём метаданных YuE2.")
                try:
                    data = json.loads(header + b'__decoded_wave__"' + suffix)
                except (ValueError, RecursionError):
                    raise YueError(BAD_RESPONSE) from None
                if not isinstance(data, dict) or data.get("audio") != "__decoded_wave__" or not audio.tell():
                    raise YueError(BAD_RESPONSE)
                return _score(data, supplied_score)
    raise YueError(BAD_RESPONSE)


class Yue2:
    @staticmethod
    def endpoint_id(url: str) -> str:
        return hashlib.sha256(str(httpx.URL(url)).rstrip("/").encode()).hexdigest()

    def __init__(self, http: httpx.AsyncClient, url: str, *, guidance: float = 1, steps: int = 8):
        self.http = http
        self.base = url.rstrip("/")
        self.guidance = guidance
        self.steps = steps
        self.configuration_id = self.endpoint_id(url)

    def payload(self, brief: dict, *, abc: str | None = None, seed: int | None = None) -> dict:
        approved = Brief.model_validate(brief)
        if approved.instrumental:
            raise YueError("Для YuE2 нужен вокальный черновик с текстом песни.")
        tempo = "slow tempo" if approved.bpm < 90 else "fast tempo" if approved.bpm >= 130 else "mid-tempo"
        options = {"style": f"{approved.style}, {tempo}", "cot": "full", "guidance_scale": self.guidance,
                   "num_inference_steps": self.steps}
        if abc is not None:
            options["abc"] = abc
        return {"model": "yue2", "request": {"options": options, "lyrics": approved.lyrics,
                                           "seed": secrets.randbelow(2**31) if seed is None else seed}}

    async def health(self):
        try:
            async with asyncio.timeout(6):
                async def get(path):
                    response = await self.http.get(self.base + path, follow_redirects=False, timeout=4,
                                                   extensions={"health_probe": True})
                    response.raise_for_status()
                    return response.json()

                health = await get("/health")
                models = await get("/v1/models")
                if health.get("status") != "ok" or not any(isinstance(m, dict) and m.get("id") == "yue2"
                                                             for m in models["data"]):
                    raise YueError("Модель yue2 недоступна на сервере YuE2.")
        except (httpx.HTTPError, TimeoutError) as exc:
            raise YueError(DISCONNECTED) from exc
        except (KeyError, AttributeError, TypeError, json.JSONDecodeError) as exc:
            raise YueError(BAD_RESPONSE) from exc

    async def _run(self, payload: dict, destination: Path, limit: int):
        partial = destination.with_name(destination.name + ".partial")
        try:
            with partial.open("wb") as target:
                async with asyncio.timeout(600), self.http.stream(
                    "POST", self.base + "/v1/tasks/run", json=payload, follow_redirects=False,
                    timeout=httpx.Timeout(600, connect=5, pool=5),
                ) as response:
                    if 400 <= response.status_code < 500 and response.status_code != 408:
                        raise YueError(f"YuE2 отклонил запрос (HTTP {response.status_code}).")
                    response.raise_for_status()
                    async for chunk in response.aiter_bytes(CHUNK):
                        if target.tell() + len(chunk) > limit:
                            raise YueError("Ответ YuE2 превышает допустимый размер.")
                        target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
            partial.replace(destination)
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout) as exc:
            raise YueOffline(DISCONNECTED) from exc
        except (httpx.HTTPError, TimeoutError) as exc:
            raise YueUncertain(UNCERTAIN) from exc
        finally:
            partial.unlink(missing_ok=True)

    async def generate(self, payload: dict, response_path: Path):
        await self._run(payload, response_path, MAX_RESPONSE)

    async def plan(self, brief: dict) -> str:
        payload = self.payload(brief)
        payload["request"]["options"]["stop_after"] = "abc"
        with TemporaryDirectory(prefix="yue-plan-") as directory:
            path = Path(directory) / "plan.json"
            await self._run(payload, path, MAX_METADATA)
            try:
                data = json.loads(path.read_bytes())
            except (ValueError, RecursionError):
                raise YueError(BAD_RESPONSE) from None
            return _score(data)

    @staticmethod
    async def finish(response_path: Path, audio_path: Path, score_path: Path, *, supplied_score: str | None = None) -> float:
        with TemporaryDirectory(prefix=".encoding-", dir=audio_path.parent) as directory:
            wav = Path(directory) / "source.wav"
            flac = Path(directory) / "track.flac"
            score = Path(directory) / "score.abc"
            abc = await asyncio.to_thread(_extract, response_path, wav, supplied_score)
            score.write_text(abc, encoding="utf-8")
            try:
                process = await asyncio.create_subprocess_exec(
                    "ffmpeg", "-nostdin", "-loglevel", "error", "-xerror", "-protocol_whitelist", "file",
                    "-f", "wav", "-i", str(wav), "-map", "0:a:0", "-map_metadata", "-1", "-c:a", "flac", str(flac),
                    stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
                )
            except FileNotFoundError as exc:
                raise YueError("Для сохранения трека требуется FFmpeg.") from exc
            try:
                code = await asyncio.wait_for(process.wait(), timeout=120)
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            if code != 0:
                raise YueError("Не удалось подготовить FLAC из ответа YuE2.")
            try:
                duration = FLAC(flac).info.length
            except (OSError, ValueError, MutagenError) as exc:
                raise YueError("Не удалось определить длительность FLAC.") from exc
            if duration <= 0:
                raise YueError("YuE2 вернул пустой аудиофайл.")
            score.replace(score_path)
            flac.replace(audio_path)
            return duration
