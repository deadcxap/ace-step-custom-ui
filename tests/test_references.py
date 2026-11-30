import io
import shutil
import wave

import pytest
from starlette.datastructures import UploadFile

from app.references import MAX_BYTES, References


def audio_fixture():
    data = io.BytesIO()
    with wave.open(data, "wb") as audio:
        audio.setparams((1, 2, 48000, 0, "NONE", ""))
        audio.writeframes(b"\x00\x00" * 48000 + b"\x10\x01" * 48000)
    data.seek(0)
    return UploadFile(data, filename="recording.wav")


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the crop integration test")
async def test_previewed_interval_is_published_and_presets_survive_pruning(tmp_path):
    refs = References(tmp_path)
    named = await refs.save(audio_fixture(), None, 1, 1.5, "Трек")
    clip = refs.path(named["id"])
    with wave.open(str(clip), "rb") as audio:
        assert audio.getnframes() == 24000
        assert audio.getnchannels() == 2
        assert any(audio.readframes(10))
    unnamed = await refs.save(None, named["id"], 0.1, 0.4, None)
    assert named["id"] != unnamed["id"]
    refs.prune({unnamed["id"]}, older_than=0)
    assert refs.path(unnamed["id"]) is not None
    reopened = References(tmp_path)
    reopened.prune(set(), older_than=0)
    assert reopened.presets() == [named]
    assert reopened.path(unnamed["id"]) is None
    assert reopened.path(named["id"]).exists()


@pytest.mark.asyncio
async def test_reject_bad_reference_before_decoding(tmp_path):
    refs = References(tmp_path)
    assert refs.path("../.env") is None
    with pytest.raises(ValueError, match="не найден"):
        await refs.save(None, "../.env", 0, 1, None)
    with pytest.raises(ValueError, match="конец"):
        await refs.save(audio_fixture(), None, 2, 1, None)
    # Exactly 180 seconds at tenth-second offsets must pass the maximum-length check.
    with pytest.raises(ValueError, match="Подтвердите"):
        await refs.save(audio_fixture(), None, 76.1, 256.1, None)
    with pytest.raises(ValueError, match="до 180 секунд"):
        await refs.save(audio_fixture(), None, 76.1, 256.2, None, long_confirmed=True)
    oversized = UploadFile(io.BytesIO(), size=MAX_BYTES + 1)
    with pytest.raises(ValueError, match="64 МБ"):
        await refs.save(oversized, None, 0, 1, None)
    assert not list(refs.directory.iterdir())


@pytest.mark.asyncio
@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="FFmpeg is required for the crop integration test")
async def test_consent_applies_to_selected_length_and_saved_presets(tmp_path):
    refs = References(tmp_path)
    data = io.BytesIO()
    with wave.open(data, "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", ""))
        audio.writeframes(bytes(32 * 8000 * 2))
    data.seek(0)
    named = await refs.save(UploadFile(data, filename="long.wav"), None, 0, 32, "Ритм", long_confirmed=True)
    for end in (30.001, 32):
        with pytest.raises(ValueError, match="Подтвердите"):
            await refs.save(None, named["id"], 0, end, None)
    assert await refs.save(None, named["id"], 0, 32 - 1 / 44100, None, long_confirmed=True) == named
    assert len(list(refs.directory.iterdir())) == 1
    shorter = await refs.save(None, named["id"], 2, 32, None)
    assert shorter["id"] != named["id"]
