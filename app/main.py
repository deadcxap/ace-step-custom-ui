import asyncio
import errno
import logging
import os
import sqlite3
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.clients.ace_step import AceStep
from app.clients.openrouter import BASE_URL, OpenRouter
from app.config import Settings
from app.health import Health, ServiceClient, check_endpoint
from app.logs import log_startup, log_task_failure
from app.queue import Queue
from app.references import References
from app.storage import Storage
from app.web import attach_routes


logger = logging.getLogger("uvicorn.error.panel")


def create_app(settings: Settings | None = None, *, transport=None, poll_interval=2.5, deadline=180):
    log_startup()
    config = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        health = Health()
        async with ServiceClient(health, transport=transport, timeout=httpx.Timeout(30, connect=5),
                                 follow_redirects=False, trust_env=False) as http:
            state = app.state
            state.config = config
            state.health = health
            try:
                state.store = Storage(config.data_dir, config.username, config.password)
                state.refs = References(config.data_dir)
                state.queue = Queue(config.data_dir, AceStep(http, config.ace_url, config.ace_key),
                                    poll_interval=poll_interval, deadline=deadline)
            except (sqlite3.OperationalError, OSError) as exc:
                # Extended SQLite result codes store the primary code in the low byte.
                code = getattr(exc, "sqlite_errorcode", 0) & 0xff
                if (code in {sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM}
                        or getattr(exc, "errno", None) in {errno.EACCES, errno.EPERM, errno.EROFS}):
                    exc.add_note(f"Проверьте хранилище DATA_DIR={config.data_dir}. "
                                 f"Процессу с UID {os.geteuid()} нужны права записи в каталог и файлы баз SQLite. "
                                 "Для каталога, подключённого с хоста, проверьте его права на хосте и режим rw.")
                raise
            state.llm = OpenRouter(http, config.model, config.router_key, config.effort)
            # A crash can occur after durable enqueue and before the consumed draft is removed.
            consumed = {job["id"] for job in state.queue.state()}
            for draft in state.store.drafts():
                if draft["id"] in consumed:
                    state.store.remove_draft(draft["id"])
            def prune_references():
                state.refs.prune({d["reference_id"] for d in state.store.drafts() if d["reference_id"]})

            async def clean_unused_references():
                while True:
                    await asyncio.sleep(3600)
                    prune_references()

            prune_references()
            model_lock = asyncio.Lock()
            state.model_error = "Проверяем модель OpenRouter."

            async def ensure_model():
                async with model_lock:
                    if state.model_error is not None:
                        try:
                            await state.llm.check_model()
                        except ValueError as exc:
                            state.model_error = str(exc)
                            raise
                        state.model_error = None
                        logger.info("Модель OpenRouter готова к созданию черновиков.")

            async def check_router():
                await ensure_model()
                await check_endpoint(http, BASE_URL + "/key", config.router_key, "openrouter")

            state.ensure_model = ensure_model
            health.probes = {
                "ace": lambda: check_endpoint(http, config.ace_url + "/v1/stats", config.ace_key, "ace"),
                "openrouter": check_router,
            }
            logger.info("Хранилище открыто. Проверяем модель OpenRouter.")
            try:
                await ensure_model()
            except ValueError as exc:
                health.observe("openrouter", str(exc))
                logger.warning("%s", exc)
            worker = asyncio.create_task(state.queue.run(), name="song-queue")
            cleaner = asyncio.create_task(clean_unused_references(), name="reference-cleanup")
            worker.add_done_callback(log_task_failure)
            cleaner.add_done_callback(log_task_failure)
            try:
                yield
            finally:
                cleaner.cancel()
                worker.cancel()
                await health.close()
                with suppress(asyncio.CancelledError):
                    await cleaner
                with suppress(asyncio.CancelledError):
                    await worker

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    attach_routes(app)
    return app
