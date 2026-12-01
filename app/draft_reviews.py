"""Run advisory lyric checks without tying a paid request to one browser tab."""

import asyncio
import logging
from uuid import uuid4

from app.clients.openrouter import OpenRouterError
from app.storage import lyrics_hash


logger = logging.getLogger("uvicorn.error.panel.reviews")


class DraftReviews:
    def __init__(self, state):
        self.state = state
        self.active = {}
        self.tasks = set()

    def start(self, store, key, lyrics):
        record = store.review_record(key)
        digest = lyrics_hash(lyrics)
        previous = self.active.get(key)
        if (previous and not previous[1].done() and record and record["ticket"] == previous[0]
                and record["hash"] == digest and record["result"]["status"] == "pending"):
            return previous[1]

        ticket = uuid4().hex
        # An edit during a retry can still carry forward untouched passages from the last verdict.
        findings = record["result"]["findings"] if record and record["hash"] == digest else []
        pending = {"status": "pending", "findings": findings}
        if not store.start_review(key, {"ticket": ticket, "hash": digest, "result": pending}):
            return None
        task = asyncio.create_task(self._run(store, key, lyrics, ticket, previous), name="lyric-review")
        self.tasks.add(task)
        self.active[key] = (ticket, task)

        def finished(done):
            self.tasks.discard(done)
            if self.active.get(key) == (ticket, done):
                self.active.pop(key)
            if not done.cancelled() and (error := done.exception()) is not None:
                logger.error("Ошибка обработки проверки черновика %s: %s", key, type(error).__name__)

        task.add_done_callback(finished)
        return task

    async def _run(self, store, key, lyrics, ticket, previous):
        if previous:
            await previous[1]
        record = store.review_record(key)
        if not record or record["ticket"] != ticket or record["result"]["status"] != "pending":
            return None
        charges = []
        try:
            client = await self.state.runtime.ensure_review_model()
            if not store.begin_review_call(key, ticket):
                return None
            with self.state.health.drafting():
                findings = await client.review_lyrics(lyrics, on_usage=charges.append)
            result = {"status": "flagged" if findings else "clean", "findings": findings}
        except Exception as exc:
            # Provider failures must leave the streamer able to edit, retry or approve.
            detail = str(exc) if isinstance(exc, OpenRouterError) else "Не удалось проверить текст через OpenRouter."
            logger.warning("Ошибка проверки текста черновика %s. %s", key, detail)
            result = {"status": "error", "findings": [], "detail": detail}
        return result if store.finish_review(key, ticket, result, charges) else None

    async def wait_for_active(self, key):
        # Account for an already requested review before the draft moves to history.
        if current := self.active.get(key):
            await asyncio.shield(current[1])

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
