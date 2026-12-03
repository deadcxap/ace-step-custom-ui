"""Administrator-only preference endpoints. All changes in one form commit together."""

import json
import math
from typing import Literal

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from app.presentation import PRESENTATION_KEYS, validate_field
from app.runtime_settings import RUNTIME_KEYS

router = APIRouter()
ADMIN_CREDENTIALS = {"ADMIN_USERNAME", "ADMIN_PASSWORD"}
MAX_SETTINGS_BYTES = 3 * 1024 * 1024


def engine_status(state):
    queue = state.queue
    pinned = queue.required_configuration()
    return {"name": queue.engine_name, "health": state.health.snapshot()["services"]["ace"],
            "required_engine": pinned["engine"] if pinned else None, "uncertain": queue.uncertain_token()}


@router.get("/api/admin/engine")
async def get_engine(request: Request):
    return engine_status(request.app.state)


def runware_credentials(runtime):
    client = runtime.runware_client
    return (client.url, client.key) if client else ("", "")


@router.get("/api/admin/balances")
async def get_balance(request: Request, service: Literal["runware", "openrouter"]):
    state = request.app.state
    if service == "openrouter":
        key = state.runtime.values["OPENROUTER_API_KEY"]
        balance = await state.balances.openrouter(key)
        if key != state.runtime.values["OPENROUTER_API_KEY"]:
            raise HTTPException(409, "Ключ OpenRouter изменился. Обновите сведения о лимите.")
        return {"service": service, **balance}

    connection = runware_credentials(state.runtime)
    balance = await state.balances.runware(*connection)
    if connection != runware_credentials(state.runtime):
        raise HTTPException(409, "Подключение Runware изменилось. Обновите сведения о балансе.")
    if balance["status"] == "unconfigured" and state.runtime.values["RUNWARE_API_KEY"]:
        balance["detail"] = state.runtime.runware_issue
    statistics = state.queue.runware_statistics()
    rate = statistics["cost_per_minute_usd"]
    remaining = balance["remaining_usd"]
    estimate = None
    if remaining is not None and rate is not None and rate > 0:
        minutes = max(0, remaining) / rate
        if math.isfinite(minutes):
            estimate = minutes
    return {"service": service, **balance, "statistics": statistics, "estimated_minutes": estimate}


class ResumeGeneration(BaseModel):
    token: str = Field(min_length=1, max_length=128)


@router.post("/api/admin/engine/resume")
async def resume_engine(request: Request, body: ResumeGeneration):
    state = request.app.state
    async with state.runtime.lock:
        with state.store.connect() as db:
            state.store.require_admin_session(db, request.cookies.get("ace_session"))
        try:
            state.queue.release_uncertain(body.token)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return engine_status(state)


def snapshot(request):
    state = request.app.state
    presentation, values = state.presentation.read()
    fields = {**state.runtime.snapshot(), **presentation}
    with state.store.connect() as db:
        admin = state.store.admin_overrides(db)
    for key in ADMIN_CREDENTIALS:
        fields[key] = {"source": "override" if key in admin else "external",
                       "value": admin.get(key) if key == "ADMIN_USERNAME" else None}
    return {"fields": fields, "catalog": {"examples": values["REQUEST_EXAMPLES"], "styles": values["STYLE_CATALOG"]}}


@router.get("/api/admin/settings")
async def get_settings(request: Request):
    return snapshot(request)


@router.patch("/api/admin/settings")
async def patch_settings(request: Request):
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "Отправьте настройки в формате JSON.")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_SETTINGS_BYTES:
            raise HTTPException(413, "Слишком большой объём настроек.")
        body.extend(chunk)
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        raise HTTPException(422, "Проверьте формат настроек.") from None
    if not isinstance(data, dict) or set(data) != {"changes"} or not isinstance(data["changes"], dict):
        raise HTTPException(422, "Проверьте формат изменений.")
    changes = data["changes"]
    if changes.keys() - (PRESENTATION_KEYS | ADMIN_CREDENTIALS | RUNTIME_KEYS):
        raise HTTPException(422, "Неизвестная настройка.")
    state = request.app.state
    presentation = {k: validate_field(k, v) if v is not None else None
                    for k, v in changes.items() if k in PRESENTATION_KEYS}
    admin = {k: v for k, v in changes.items() if k in ADMIN_CREDENTIALS}
    token = request.cookies.get("ace_session")

    def persist(db):
        state.store.require_admin_session(db, token)
        if admin:
            state.store.set_admin_overrides(db, admin, keep_token=token)
        state.presentation.persist(db, presentation)

    await state.runtime.update({k: v for k, v in changes.items() if k in RUNTIME_KEYS}, persist=persist)
    return snapshot(request)
