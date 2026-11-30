import asyncio
import logging
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from app.clients.ace_step import AceStep
from app.clients.openrouter import OpenRouter
from app.config import Settings
from app.queue import Queue
from app.references import References
from app.storage import Storage
from app.web import attach_routes


def create_app(settings: Settings | None = None, *, transport=None, poll_interval=2.5, deadline=180):
    config = settings or Settings.from_env()

    @asynccontextmanager
    async def lifespan(app):
        async with httpx.AsyncClient(transport=transport, timeout=httpx.Timeout(30, connect=5),
                                     follow_redirects=False, trust_env=False) as http:
            state = app.state
            state.config = config
            state.store = Storage(config.data_dir, config.username, config.password)
            state.refs = References(config.data_dir)
            state.llm = OpenRouter(http, config.model, config.router_key, config.effort)
            state.queue = Queue(config.data_dir, AceStep(http, config.ace_url, config.ace_key),
                                poll_interval=poll_interval, deadline=deadline)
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
            state.model_error = None
            state.model_lock = asyncio.Lock()
            try:
                await state.llm.check_model()
            except ValueError as exc:
                state.model_error = str(exc)
                logging.getLogger("uvicorn.error").warning("%s", state.model_error)
            worker = asyncio.create_task(state.queue.run(), name="song-queue")
            cleaner = asyncio.create_task(clean_unused_references(), name="reference-cleanup")
            try:
                yield
            finally:
                cleaner.cancel()
                worker.cancel()
                with suppress(asyncio.CancelledError):
                    await cleaner
                with suppress(asyncio.CancelledError):
                    await worker

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")
    attach_routes(app)
    return app
