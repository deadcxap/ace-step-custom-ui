"""One paid Runware audio request and authenticated-panel delivery of its FLAC."""

import asyncio
import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx
from mutagen import MutagenError
from mutagen.flac import FLAC


logger = logging.getLogger("uvicorn.error.panel.runware")
API_TIMEOUT = 150
MAX_METADATA = 128 * 1024
MAX_FLAC = 256 * 1024 * 1024
MISSING_KEY = "Укажите ключ API Runware в глобальных настройках или в RUNWARE_API_KEY контейнера."
LOST_RESULT = "Ответ Runware не получен. Задача могла быть оплачена. Повтор доступен вручную."
BAD_RESULT = "Runware вернул ответ без пригодного аудиофайла."


class RunwareError(ValueError):
    """Terminal error for this generation or download."""


class DownloadPending(Exception):
    """A read-only download can be retried within the original time window."""


class InvalidFlac(RunwareError):
    """The delivered content contains no complete, decodable FLAC stream."""


@dataclass(frozen=True)
class Result:
    url: str
    metadata: dict


def _audio_url(value):
    if not isinstance(value, str) or len(value) > 8192:
        raise RunwareError(BAD_RESULT)
    try:
        url = httpx.URL(value)
        # Only the vendor's HTTPS CDN may serve an audioURL. Redirects are disabled.
        if (url.scheme == "https" and url.host.endswith(".runware.ai") and url.port in (None, 443)
                and not url.userinfo and not url.fragment):
            return str(url)
    except httpx.InvalidURL:
        pass
    raise RunwareError(BAD_RESULT)


def _redact(text, secrets):
    text = text.replace("\\/", "/")
    for value in secrets:
        if value:
            text = text.replace(value, "[скрыто]")
    text = re.sub(r"https?://[^\s\"<>]+", "[ссылка]", text, flags=re.I)
    text = re.sub(r"\bBearer\s+[^\s\"<>]+", "Bearer [скрыто]", text, flags=re.I)
    return " ".join(text.split())


def _safe_diagnostic(value, secrets, depth=0):
    if depth >= 12:
        return "[…]"
    if isinstance(value, dict):
        result = {}
        for key, child in value.items():
            field = re.sub(r"[^a-z0-9]", "", key.lower())
            private = field in {"key", "headers", "lyrics", "positiveprompt", "negativeprompt", "prompt", "signature"}
            private = private or field.endswith(("url", "uri", "token", "authorization", "password", "secret",
                                                  "apikey", "cookie", "credential", "credentials"))
            result[_redact(key, secrets)] = "[скрыто]" if private else _safe_diagnostic(child, secrets, depth + 1)
        return result
    if isinstance(value, list):
        return [_safe_diagnostic(child, secrets, depth + 1) for child in value]
    return _redact(value, secrets) if isinstance(value, str) else value


def _error(response, body, secrets):
    # Sanitize decoded values before serializing them: the same text can have many JSON encodings.
    if isinstance(body, (dict, list)):
        diagnostic = json.dumps(_safe_diagnostic(body, secrets), ensure_ascii=False)[:2000]
        logger.warning("Runware HTTP %d: %s", response.status_code, diagnostic)
    else:
        logger.warning("Runware HTTP %d, no usable JSON error document", response.status_code)
    errors = body.get("errors") if isinstance(body, dict) else None
    if isinstance(errors, list):
        for error in errors:
            message = error.get("message") if isinstance(error, dict) else None
            if isinstance(message, str) and (message := _redact(message, secrets)):
                return RunwareError("Runware: " + message[:500])
    return RunwareError(BAD_RESULT if response.is_success else f"Runware отклонил запрос (HTTP {response.status_code}).")


class Runware:
    def __init__(self, http: httpx.AsyncClient, url: str, key: str, model: str):
        self.http = http
        self.url = url
        self.key = key
        self.model = model
        self.legacy_configuration_id = hashlib.sha256(url.encode()).hexdigest()
        self.configuration_id = hashlib.sha256(f"{url}\0{key}".encode()).hexdigest()

    async def health(self):
        if not self.key:
            raise RunwareError(MISSING_KEY)

    async def generate(self, payload: list) -> Result:
        await self.health()
        task = payload[0]
        headers = {"Authorization": "Bearer " + self.key, "Content-Type": "application/json; charset=utf-8"}
        try:
            async with asyncio.timeout(API_TIMEOUT), self.http.stream(
                "POST", self.url, headers=headers, json=payload, follow_redirects=False,
                timeout=httpx.Timeout(API_TIMEOUT, connect=10), extensions={"runware": True},
            ) as response:
                raw = bytearray()
                async for chunk in response.aiter_bytes(16384):
                    raw.extend(chunk)
                    if len(raw) > MAX_METADATA:
                        break
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError):
            raise RunwareError(LOST_RESULT) from None
        text = raw.decode("utf-8", errors="replace")
        try:
            body = json.loads(text) if len(raw) <= MAX_METADATA else None
        except (ValueError, RecursionError):
            body = None
        if response.is_success:
            try:
                entry = body["data"][0]
                if (entry["taskUUID"] != task["taskUUID"] or entry.get("taskType", "audioInference") != "audioInference"
                        or entry.get("status") == "processing"):
                    raise ValueError
                url = _audio_url(entry["audioURL"])
                audio_id = str(UUID(entry["audioUUID"]))
                metadata = {"taskUUID": task["taskUUID"], "audioUUID": audio_id}
                seed = entry.get("seed")
                if type(seed) is int:
                    metadata["seed"] = seed
                cost = entry.get("cost")
                if type(cost) in (float, int) and 0 <= cost < float("inf"):
                    metadata["cost"] = cost
                return Result(url, metadata)
            except (TypeError, KeyError, IndexError, AttributeError, ValueError):
                pass
        secrets = (self.key, task["positivePrompt"], task["settings"]["lyrics"])
        # A diagnostic string can itself contain a JSON-encoded copy of the input.
        escaped = tuple(json.dumps(value, ensure_ascii=ascii_only)[1:-1] for value in secrets for ascii_only in (True, False))
        raise _error(response, body, (*secrets, *escaped))


async def flac_duration(path: Path) -> float:
    try:
        info = FLAC(path).info
    except (MutagenError, ValueError):
        raise InvalidFlac("Runware вернул повреждённый FLAC.") from None
    # The header may outlive a truncated download or omit the sample count on streaming encoders.
    # Decode to a null sink and use a sample-count time base, independent of input timestamps.
    process = await asyncio.create_subprocess_exec(
        "ffmpeg", "-v", "error", "-nostdin", "-xerror", "-err_detect", "crccheck+bitstream+buffer+explode",
        "-protocol_whitelist", "file", "-f", "flac", "-i", str(path), "-map", "0:a:0",
        "-af", "asettb=1/sr,asetpts=N", "-progress", "pipe:1",
        "-nostats", "-f", "null", "-", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        try:
            output, _ = await asyncio.wait_for(process.communicate(), timeout=30)
        except TimeoutError:
            raise RunwareError("Не удалось определить длительность FLAC.") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    timestamps = re.findall(rb"^out_time_us=(\d+)$", output, re.M)
    if process.returncode != 0 or not timestamps or info.sample_rate <= 0:
        raise InvalidFlac("Runware вернул пустой или повреждённый FLAC.")
    samples = (int(timestamps[-1]) * info.sample_rate + 500_000) // 1_000_000
    if samples <= 0 or (info.total_samples and samples != info.total_samples):
        raise InvalidFlac("Runware вернул неполный FLAC.")
    return samples / info.sample_rate


async def download_flac(http: httpx.AsyncClient, url: str, destination: Path, remaining: float) -> float:
    url = _audio_url(url)
    partial = destination.with_suffix(".flac.partial")
    try:
        async with asyncio.timeout(remaining), http.stream(
            "GET", url, follow_redirects=False, timeout=min(remaining, 30), extensions={"runware": True}
        ) as response:
            if response.status_code == 404 or response.is_server_error:
                raise DownloadPending()
            if response.status_code != 200:
                raise RunwareError(f"Runware не отдал файл (HTTP {response.status_code}).")
            with partial.open("wb") as target:
                async for chunk in response.aiter_bytes(128 * 1024):
                    if target.tell() + len(chunk) > MAX_FLAC:
                        raise RunwareError("Файл Runware превышает допустимый размер.")
                    target.write(chunk)
                target.flush()
                os.fsync(target.fileno())
        seconds = await flac_duration(partial)
        partial.replace(destination)
        return seconds
    except InvalidFlac as exc:
        raise DownloadPending(str(exc)) from None
    except (httpx.RequestError, TimeoutError):
        raise DownloadPending() from None
    finally:
        partial.unlink(missing_ok=True)
