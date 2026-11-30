import asyncio
import logging
import secrets
from functools import reduce
from pathlib import Path
from typing import Literal
from weakref import WeakValueDictionary
from urllib.parse import parse_qsl, urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, StrictBool
from starlette.types import Receive, Scope, Send

from app.briefs import Brief, EditableBrief
from app.clients.openrouter import OpenRouterError
from app.login_throttle import LoginThrottle
from app.sources.manual import ManualRequest
from app.song_catalog import song_catalog
from app.storage import SESSION_SECONDS
from app.usage import add_usage, empty_usage

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
COOKIE = "ace_session"
MAX_LOGIN_BYTES = 8 * 1024
logger = logging.getLogger("uvicorn.error.panel.drafts")


class DraftEdit(BaseModel):
    brief: EditableBrief
    reference_id: str | None = None


class DraftApproval(DraftEdit):
    brief: Brief


class DraftRegeneration(BaseModel):
    instrumental: StrictBool


class PlaybackSettings(BaseModel):
    autoplay: bool
    sound: Literal["chime", "bell", "off"]


async def read_login_credentials(request: Request) -> tuple[str, str]:
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "application/x-www-form-urlencoded":
        raise HTTPException(415, "Для входа используйте форму логина и пароля.")

    try:
        declared_size = int(request.headers.get("content-length", "0"))
    except ValueError:
        raise HTTPException(400, "Некорректный размер формы входа.") from None
    if declared_size < 0:
        raise HTTPException(400, "Некорректный размер формы входа.")
    if declared_size > MAX_LOGIN_BYTES:
        raise HTTPException(413, "Форма входа слишком велика.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_LOGIN_BYTES:
            raise HTTPException(413, "Форма входа слишком велика.")
        body.extend(chunk)

    try:
        fields = dict(parse_qsl(body.decode("utf-8"), strict_parsing=True, errors="strict", max_num_fields=2))
        return fields["username"], fields["password"]
    except (KeyError, ValueError):
        raise HTTPException(422, "Заполните поля логина и пароля.") from None


class TrackResponse(FileResponse):
    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            track = open(self.path, "rb")
        except FileNotFoundError:
            raise HTTPException(404, "Трек не найден.") from None
        with track:
            # Keep the Linux inode readable across an unlink, including range requests.
            self.path = f"/proc/self/fd/{track.fileno()}"
            # Only this process can reopen its descriptor for the response body.
            extensions = {k: v for k, v in scope.get("extensions", {}).items() if k != "http.response.pathsend"}
            await super().__call__({**scope, "extensions": extensions}, receive, send)


def attach_routes(app: FastAPI):
    state = app.state
    login_throttle = LoginThrottle()
    # An approval must include charges from any regeneration already in flight.
    draft_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @app.middleware("http")
    async def access(request: Request, call_next):
        path = request.url.path
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if (request.headers.get("sec-fetch-site") == "cross-site" or
                    (origin and urlsplit(origin).netloc != request.headers.get("host"))):
                return JSONResponse({"detail": "Откройте панель и повторите действие."}, status_code=403)
        if path not in {"/login", "/robots.txt"} and not path.startswith("/static/"):
            if not state.store.authenticated(request.cookies.get(COOKIE)):
                if path.startswith("/api/"):
                    return JSONResponse({"detail": "Войдите в панель."}, status_code=401)
                return RedirectResponse("/login", status_code=303)
        response = await call_next(request)
        if not path.startswith("/static/"):
            response.headers["Cache-Control"] = "private, no-store"
        if path == "/login":
            response.headers["X-Robots-Tag"] = "noindex, nofollow"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_fields(request, exc):
        return JSONResponse({"detail": "Проверьте заполненные поля, темп и длительность."}, status_code=422)

    @app.exception_handler(ValueError)
    async def business_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/robots.txt", response_class=PlainTextResponse)
    async def robots():
        return "User-agent: *\nDisallow: /\nAllow: /login$\n"

    @app.get("/login")
    async def login_page(request: Request):
        if state.store.authenticated(request.cookies.get(COOKIE)):
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request=request, name="login.html", context={"error": None})

    @app.post("/login")
    async def login(request: Request):
        username, password = await read_login_credentials(request)
        source = request.client.host if request.client else "unknown"
        # Keep the limit check and credential outcome together on the single HTTP worker.
        retry_after = login_throttle.retry_after(source)
        if retry_after:
            return templates.TemplateResponse(
                request=request, name="login.html", status_code=429, headers={"Retry-After": str(retry_after)},
                context={"error": f"Слишком много попыток входа. Повторите через {retry_after} с."},
            )
        correct_name = secrets.compare_digest(username.encode(), state.config.username.encode())
        correct_password = secrets.compare_digest(password.encode(), state.config.password.encode())
        if not (correct_name and correct_password):
            login_throttle.record_failure(source)
            return templates.TemplateResponse(request=request, name="login.html", status_code=401,
                                              context={"error": "Проверьте логин и пароль."})
        login_throttle.record_success(source)
        response = RedirectResponse("/", status_code=303)
        response.set_cookie(COOKIE, state.store.new_session(), max_age=SESSION_SECONDS,
                            httponly=True, samesite="strict",
                            secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https")
        return response

    @app.post("/logout")
    async def logout(request: Request):
        state.store.logout(request.cookies.get(COOKIE))
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(COOKIE)
        return response

    @app.get("/")
    async def panel(request: Request):
        return templates.TemplateResponse(request=request, name="index.html", context={"song_catalog": song_catalog()})

    @app.get("/api/state")
    async def current_state():
        return {"drafts": state.store.drafts(), "jobs": state.queue.state(), "presets": state.refs.presets(),
                "settings": state.store.settings(), "model_error": state.model_error,
                "health": state.health.snapshot()}

    @app.get("/api/health")
    async def service_health():
        return state.health.snapshot()

    async def generate(text, on_usage, draft_id=None, instrumental=None):
        operation = "Создание черновика" if draft_id is None else f"Пересоздание черновика {draft_id}"
        logger.info("%s через OpenRouter.", operation)
        try:
            await state.ensure_model()
            return (await state.llm.generate(text, on_usage=on_usage, instrumental=instrumental)).model_dump()
        except OpenRouterError as exc:
            logger.warning("%s не удалось. %s", operation, exc)
            raise

    def draft_or_404(key):
        draft = state.store.draft(key)
        if draft is None:
            raise HTTPException(404, "Черновик уже закрыт.")
        return draft

    def selected_reference(key):
        if key is None:
            return None
        path = state.refs.path(key)
        if path is None:
            raise HTTPException(404, "Аудиореференс не найден. Выберите фрагмент заново.")
        return path

    @app.post("/api/drafts", status_code=201)
    async def new_draft(payload: ManualRequest):
        samples = []
        brief = await generate(payload.request, samples.append)
        usage = reduce(add_usage, samples, empty_usage()) if samples else None
        draft = state.store.create_draft(payload.request, brief, usage=usage)
        logger.info("Создан черновик %s.", draft["id"])
        return draft

    @app.post("/api/drafts/{key}/regenerate")
    async def regenerate(key: str, payload: DraftRegeneration | None = None):
        async with draft_locks.setdefault(key, asyncio.Lock()):
            draft = draft_or_404(key)
            saved = draft["brief"]
            instrumental = payload.instrumental if payload is not None else saved.get("instrumental", False)
            brief = await generate(draft["request"], lambda sample: state.store.add_usage(key, sample),
                                   key, instrumental=instrumental)
            if brief["instrumental"]:
                # Regenerate the arrangement while retaining words hidden by the editor.
                brief["lyrics"] = saved["lyrics"]
                brief["language"] = saved.get("language", brief["language"])
            updated = state.store.update_draft(key, brief, draft["reference_id"], draft["revision"])
            if updated is None:
                logger.warning("Черновик %s успели изменить или закрыть во время пересоздания.", draft["id"])
                raise HTTPException(409, "Черновик изменился во время генерации. Откройте его снова.")
            logger.info("Черновик %s пересоздан.", draft["id"])
            return updated

    @app.put("/api/drafts/{key}")
    async def update(key: str, payload: DraftEdit):
        selected_reference(payload.reference_id)
        draft = state.store.update_draft(key, payload.brief.model_dump(), payload.reference_id)
        if draft is None:
            raise HTTPException(404, "Черновик уже закрыт.")
        return draft

    @app.post("/api/drafts/{key}/approve")
    async def approve(key: str, payload: DraftApproval):
        async with draft_locks.setdefault(key, asyncio.Lock()):
            draft = state.store.draft(key)
            if draft is None:
                if any(job["id"] == key for job in state.queue.state()):
                    return {"ok": True, "id": key}
                raise HTTPException(404, "Черновик уже закрыт.")
            approved = payload.brief.model_dump()
            if approved["instrumental"]:
                approved["lyrics"] = ""
            state.queue.enqueue(key, draft["request"], approved,
                                selected_reference(payload.reference_id), usage=draft["usage"])
            state.store.remove_draft(key)
            return {"ok": True, "id": key}

    @app.delete("/api/drafts/{key}")
    async def discard(key: str):
        state.store.remove_draft(key)
        return {"ok": True}

    @app.delete("/api/queue/{key}")
    async def withdraw(key: str):
        state.queue.withdraw(key)
        return {"ok": True}

    @app.get("/api/history/{key}")
    async def history_detail(key: str):
        detail = await state.queue.history_detail(key)
        if detail is None:
            raise HTTPException(404, "Запись истории не найдена.")
        return detail

    @app.post("/api/history/{key}/variant", status_code=201)
    def new_variant(key: str):
        with state.queue.variant_source(key) as source:
            if source is None:
                raise HTTPException(404, "Запись истории не найдена.")
            request, brief, clip, missing_reference = source
            try:
                reference_id = state.refs.copy_approved_clip(clip) if clip is not None else None
            except OSError as exc:
                raise ValueError("Не удалось скопировать аудиореференс.") from exc
        draft = state.store.create_draft(request, brief, usage=empty_usage(), reference_id=reference_id,
                                         missing_reference=missing_reference)
        logger.info("Создан черновик варианта %s.", draft["id"])
        return draft

    @app.delete("/api/history/{key}")
    async def delete_result(key: str):
        state.queue.delete(key)
        return {"ok": True}

    @app.delete("/api/history")
    async def clear_history():
        state.queue.clear_history()
        return {"ok": True}

    @app.get("/api/audio/{key}")
    async def audio(key: str, download: bool = False):
        path = state.queue.media(key)
        if path is None:
            raise HTTPException(404, "Трек не найден.")
        return TrackResponse(path, media_type="audio/mpeg", filename=f"song-{key}.mp3" if download else None)

    @app.put("/api/settings")
    async def save_settings(payload: PlaybackSettings):
        state.store.save_settings(payload.autoplay, payload.sound)
        return {"ok": True}

    @app.post("/api/references", status_code=201)
    async def save_reference(start: float = Form(...), end: float = Form(...), name: str | None = Form(None),
                             file: UploadFile | None = File(None), source_id: str | None = Form(None),
                             long_confirmed: bool = Form(False)):
        return await state.refs.save(file, source_id, start, end, name, long_confirmed)

    @app.get("/api/references/{key}/audio")
    async def preview_reference(key: str):
        return FileResponse(selected_reference(key), media_type="audio/wav")
