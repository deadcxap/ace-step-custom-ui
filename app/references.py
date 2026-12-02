import asyncio
import math
import re
import shutil
import tempfile
import time
import wave
from contextlib import suppress
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from starlette.datastructures import UploadFile


MAX_BYTES = 64 * 1024 * 1024
MAX_SECONDS = 180
RECOMMENDED_MAX_SECONDS = 30
CLIP_ID = re.compile(r"[0-9a-f]{32}")


class References:
    """An immutable WAV plus its optional preset name is published by one rename."""

    def __init__(self, data_dir: Path, encoders: asyncio.Semaphore | None = None):
        self.directory = data_dir / "references"
        self.directory.mkdir(parents=True, exist_ok=True)
        self.encoders = encoders if encoders is not None else asyncio.Semaphore(2)

    def for_user(self, owner: str):
        if owner == "admin":
            return self
        if not CLIP_ID.fullmatch(owner):
            raise ValueError("Некорректный идентификатор студии.")
        return References(self.directory.parent / "studios" / owner, self.encoders)

    def prune_studios(self, keep_ids: set[str]) -> None:
        self.prune(keep_ids)
        for directory in (self.directory.parent / "studios").glob("*/references"):
            if CLIP_ID.fullmatch(directory.parent.name) and directory.is_dir():
                self.for_user(directory.parent.name).prune(keep_ids)

    def path(self, id: str) -> Path | None:
        if not CLIP_ID.fullmatch(id):
            return None
        clip = self.directory / id / "clip.wav"
        return clip if clip.is_file() else None

    def preset_name(self, id: str) -> str | None:
        if not CLIP_ID.fullmatch(id):
            return None
        try:
            return (self.directory / id / "name.txt").read_text(encoding="utf-8")
        except FileNotFoundError:
            return None

    def presets(self) -> list[dict]:
        presets = [
            {"id": name.parent.name, "name": name.read_text(encoding="utf-8")}
            for name in self.directory.glob("*/name.txt")
            if CLIP_ID.fullmatch(name.parent.name)
        ]
        return sorted(presets, key=lambda preset: preset["name"].casefold())

    def copy_approved_clip(self, source: BinaryIO) -> str:
        """Give a new draft its own selection, even if the original job is deleted."""
        key = uuid4().hex
        with tempfile.TemporaryDirectory(prefix=".editing-", dir=self.directory) as temp:
            selection = Path(temp) / key
            selection.mkdir()
            target = selection / "clip.wav"
            try:
                target.hardlink_to(source.name)
            except OSError:
                # The archive may have been unlinked or live on a separate mount.
                with target.open("wb") as destination:
                    shutil.copyfileobj(source, destination)
            selection.rename(self.directory / key)
        return key

    async def save(
        self,
        file: UploadFile | None,
        source_id: str | None,
        start: float,
        end: float,
        name: str | None,
        long_confirmed: bool = False,
    ) -> dict:
        if (file is None) == (source_id is None):
            raise ValueError("Выберите один аудиофайл или сохранённый фрагмент.")
        if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end:
            raise ValueError("Проверьте начало и конец выделенного фрагмента.")
        length = end - start
        if length > MAX_SECONDS + 1e-9:
            raise ValueError("Длительность аудиореференса — до 180 секунд.")
        if length > RECOMMENDED_MAX_SECONDS + 1e-9 and not long_confirmed:
            raise ValueError("Подтвердите использование фрагмента длиннее 30 секунд.")
        name = (name or "").strip() or None
        if name and len(name) > 80:
            raise ValueError("Сократите название пресета до 80 символов.")
        if file is not None and file.size is not None and file.size > MAX_BYTES:
            raise ValueError("Максимальный размер аудиофайла — 64 МБ.")

        async with self.encoders:
            with tempfile.TemporaryDirectory(prefix=".editing-", dir=self.directory) as temporary:
                work = Path(temporary)
                if file is not None:
                    source = work / "upload"
                    size = 0
                    with source.open("wb") as out:
                        while data := await file.read(1024 * 1024):
                            size += len(data)
                            if size > MAX_BYTES:
                                raise ValueError("Максимальный размер аудиофайла — 64 МБ.")
                            out.write(data)
                else:
                    source = self.path(source_id)
                    if source is None:
                        raise ValueError("Аудиореференс не найден.")
                    if start == 0 and not name:
                        with wave.open(str(source), "rb") as wav:
                            seconds = wav.getnframes() / wav.getframerate()
                        # Browser resampling can shift the decoded endpoint by a few samples.
                        if abs(seconds - end) < 0.001 and (seconds <= RECOMMENDED_MAX_SECONDS or long_confirmed):
                            return {"id": source_id, "name": self.preset_name(source_id)}
                clip_id = uuid4().hex
                prepared = work / clip_id
                prepared.mkdir()
                await self._crop(source, prepared / "clip.wav", start, length)
                if name:
                    (prepared / "name.txt").write_text(name, encoding="utf-8")
                prepared.rename(self.directory / clip_id)
                return {"id": clip_id, "name": name}

    @staticmethod
    async def _crop(source: Path, target: Path, start: float, duration: float) -> None:
        try:
            process = await asyncio.create_subprocess_exec(
                "ffmpeg", "-nostdin", "-v", "error", "-threads", "1",
                "-protocol_whitelist", "file",
                "-format_whitelist", "wav,mp3,flac,ogg,aac,mov,matroska,webm,aiff,asf",
                "-ss", str(start), "-i", str(source), "-t", str(duration),
                "-map", "0:a:0", "-map_metadata", "-1", "-ac", "2", "-ar", "48000",
                "-c:a", "pcm_s16le", str(target),
                stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
        except OSError:
            raise ValueError("Не удалось запустить FFmpeg для обработки референса.") from None
        try:
            code = await asyncio.wait_for(process.wait(), timeout=60)
        except (TimeoutError, asyncio.CancelledError) as exc:
            if process.returncode is None:
                process.kill()
            await process.wait()
            if isinstance(exc, asyncio.CancelledError):
                raise
            raise ValueError("Обработка референса заняла больше минуты.") from None
        if code != 0:
            raise ValueError("Не удалось прочитать аудиофайл и вырезать выбранный фрагмент.")
        with wave.open(str(target), "rb") as wav:
            seconds = wav.getnframes() / wav.getframerate()
        if seconds == 0 or seconds < duration - 0.05:
            raise ValueError("Выбранный фрагмент выходит за границы аудиозаписи.")

    def prune(self, keep_ids: set[str], *, older_than: float = 86400) -> None:
        """Expire abandoned unnamed selections after a grace period for open editors."""
        cutoff = time.time() - older_than
        for directory in self.directory.iterdir():
            # A variant can publish its directory from a worker thread during this scan.
            with suppress(FileNotFoundError):
                if directory.name in keep_ids or not directory.is_dir() or directory.stat().st_mtime >= cutoff:
                    continue
                if directory.name.startswith(".editing-") or (
                    CLIP_ID.fullmatch(directory.name) and not (directory / "name.txt").exists()
                ):
                    shutil.rmtree(directory)
