import secrets
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel

from app.briefs import Brief
from app.sources.manual import ManualRequest
from app.storage import SESSION_SECONDS

templates = Jinja2Templates(directory=Path(__file__).parent / "templates")
COOKIE = "ace_session"


class DraftEdit(BaseModel):
    brief: Brief
    reference_id: str | None = None


class PlaybackSettings(BaseModel):
    autoplay: bool
    sound: Literal["chime", "bell", "off"]


def attach_routes(app: FastAPI):
    state = app.state

    @app.middleware("http")
    async def access(request: Request, call_next):
        path = request.url.path
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            origin = request.headers.get("origin")
            if (request.headers.get("sec-fetch-site") == "cross-site" or
                    (origin and urlsplit(origin).netloc != request.headers.get("host"))):
                return JSONResponse({"detail": "Откройте панель и повторите действие."}, status_code=403)
        if path != "/login" and not path.startswith("/static/"):
            if not state.store.authenticated(request.cookies.get(COOKIE)):
                if path.startswith("/api/"):
                    return JSONResponse({"detail": "Войдите в панель."}, status_code=401)
                return RedirectResponse("/login", status_code=303)
        response = await call_next(request)
        if not path.startswith("/static/"):
            response.headers["Cache-Control"] = "private, no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        return response

    @app.exception_handler(RequestValidationError)
    async def invalid_fields(request, exc):
        return JSONResponse({"detail": "Проверьте заполненные поля, темп и длительность."}, status_code=422)

    @app.exception_handler(ValueError)
    async def business_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.get("/login")
    async def login_page(request: Request):
        if state.store.authenticated(request.cookies.get(COOKIE)):
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(request=request, name="login.html", context={"error": None})

    @app.post("/login")
    async def login(request: Request, username: str = Form(...), password: str = Form(...)):
        correct_name = secrets.compare_digest(username.encode(), state.config.username.encode())
        correct_password = secrets.compare_digest(password.encode(), state.config.password.encode())
        if not (correct_name and correct_password):
            return templates.TemplateResponse(request=request, name="login.html", status_code=401,
                                              context={"error": "Проверьте логин и пароль."})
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
        return templates.TemplateResponse(request=request, name="index.html")

    @app.get("/api/state")
    async def current_state():
        return {"drafts": state.store.drafts(), "jobs": state.queue.state(), "presets": state.refs.presets(),
                "settings": state.store.settings(), "model_error": state.model_error}

    async def generate(text):
        if state.model_error:
            async with state.model_lock:
                if state.model_error:
                    try:
                        await state.llm.check_model()
                    except ValueError as exc:
                        state.model_error = str(exc)
                        raise
                    state.model_error = None
        return (await state.llm.generate(text)).model_dump()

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
        return state.store.create_draft(payload.request, await generate(payload.request))

    @app.post("/api/drafts/{key}/regenerate")
    async def regenerate(key: str):
        draft = draft_or_404(key)
        brief = await generate(draft["request"])
        updated = state.store.update_draft(key, brief, draft["reference_id"], draft["revision"])
        if updated is None:
            raise HTTPException(409, "Черновик изменился во время генерации. Откройте его снова.")
        return updated

    @app.put("/api/drafts/{key}")
    async def update(key: str, payload: DraftEdit):
        selected_reference(payload.reference_id)
        draft = state.store.update_draft(key, payload.brief.model_dump(), payload.reference_id)
        if draft is None:
            raise HTTPException(404, "Черновик уже закрыт.")
        return draft

    @app.post("/api/drafts/{key}/approve")
    async def approve(key: str, payload: DraftEdit):
        draft = state.store.draft(key)
        if draft is None:
            if any(job["id"] == key for job in state.queue.state()):
                return {"ok": True, "id": key}
            raise HTTPException(404, "Черновик уже закрыт.")
        state.queue.enqueue(key, draft["request"], payload.brief.model_dump(), selected_reference(payload.reference_id))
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
        return FileResponse(path, media_type="audio/mpeg", filename=f"song-{key}.mp3" if download else None)

    @app.put("/api/settings")
    async def save_settings(payload: PlaybackSettings):
        state.store.save_settings(payload.autoplay, payload.sound)
        return {"ok": True}

    @app.post("/api/references", status_code=201)
    async def save_reference(start: float = Form(...), end: float = Form(...), name: str | None = Form(None),
                             file: UploadFile | None = File(None), source_id: str | None = Form(None)):
        return await state.refs.save(file, source_id, start, end, name)

    @app.get("/api/references/{key}/audio")
    async def preview_reference(key: str):
        return FileResponse(selected_reference(key), media_type="audio/wav")
