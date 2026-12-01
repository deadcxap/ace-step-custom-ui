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
        pending = {"status": "pending", "findings": []}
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
        if not record or record["ticket"] != ticket:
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
            logger.warning("Проверка текста черновика %s не удалась (%s).", key, type(exc).__name__)
            detail = str(exc) if isinstance(exc, OpenRouterError) else "Не удалось проверить текст через OpenRouter."
            result = {"status": "error", "findings": [], "detail": detail}
        return result if store.finish_review(key, ticket, result, charges) else None

    async def before_approval(self, store, key, brief):
        if brief["instrumental"]:
            if current := self.active.get(key):
                await asyncio.shield(current[1])
            return True

        lyrics = brief["lyrics"]
        record = store.review_record(key)
        if record and record["hash"] == lyrics_hash(lyrics) and record["result"]["status"] != "pending":
            return True
        task = self.start(store, key, lyrics)
        return task is not None and await asyncio.shield(task) is not None

    async def close(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
