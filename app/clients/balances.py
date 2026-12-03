"""On-demand provider balances shared by the admin settings and the status popover."""

import asyncio
import hashlib
import json
import math
import time
from dataclasses import dataclass, field
from uuid import uuid4

import httpx

from app.clients.openrouter import BASE_URL


CACHE_SECONDS = 60
MAX_RESPONSE_BYTES = 1024 * 1024


@dataclass
class _Account:
    identity: tuple[str, bytes]
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_check: float = 0
    status: str = "unavailable"
    remaining: float | None = None
    limit: float | None = None
    updated: float | None = None

    def snapshot(self):
        return {"status": self.status, "remaining_usd": self.remaining, "limit_usd": self.limit,
                "updated_at": self.updated}


def _empty(status):
    return {"status": status, "remaining_usd": None, "limit_usd": None, "updated_at": None}


def _amount(value):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Invalid balance")
    return float(value)


class Balances:
    def __init__(self, http: httpx.AsyncClient, *, clock=time.time, monotonic=time.monotonic):
        self.http = http
        self.clock = clock
        self.monotonic = monotonic
        self.accounts: dict[str, _Account] = {}

    async def openrouter(self, key: str | None):
        return await self._get("openrouter", BASE_URL + "/key", key)

    async def runware(self, url: str, key: str | None):
        return await self._get("runware", url, key)

    async def _get(self, provider, url, key):
        if not key:
            self.accounts.pop(provider, None)
            return _empty("unconfigured")
        identity = (url, hashlib.sha256(key.encode()).digest())
        account = self.accounts.get(provider)
        if account is None or account.identity != identity:
            account = self.accounts[provider] = _Account(identity)
        async with account.lock:
            if self.accounts.get(provider) is not account:
                return _empty("unavailable")
            if self.monotonic() >= account.next_check:
                # Until a fresh read succeeds, keep any previously confirmed amount and timestamp.
                account.status = "stale" if account.updated is not None else "unavailable"
                try:
                    async with asyncio.timeout(6):
                        remaining, limit = await self._read(provider, url, key)
                except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError, KeyError, TypeError,
                        OverflowError, RecursionError):
                    pass
                else:
                    account.remaining, account.limit = remaining, limit
                    account.updated = self.clock()
                    account.status = "unlimited" if remaining is None else "ok"
                finally:
                    account.next_check = self.monotonic() + CACHE_SECONDS
            # A different key can finish loading while this account is waiting on the provider.
            if self.accounts.get(provider) is not account:
                return _empty("unavailable")
            return account.snapshot()

    async def _read(self, provider, url, key):
        cloud = provider == "runware"
        task = {"taskType": "accountManagement", "taskUUID": str(uuid4()), "operation": "getDetails"} if cloud else None
        async with self.http.stream("POST" if cloud else "GET", url, json=[task] if cloud else None,
                                    headers={"Authorization": f"Bearer {key}"}, follow_redirects=False,
                                    timeout=6, extensions={"balance_request": True}) as response:
            response.raise_for_status()
            raw = bytearray()
            async for chunk in response.aiter_bytes(16384):
                if len(raw) + len(chunk) > MAX_RESPONSE_BYTES:
                    raise ValueError("Account response too large")
                raw.extend(chunk)
        data = json.loads(raw)["data"]
        if cloud:
            entry, = data
            if entry["taskUUID"] != task["taskUUID"] or entry.get("operation", "getDetails") != "getDetails":
                raise ValueError("Unexpected account response")
            return _amount(entry["balance"]), None
        # A null cap explicitly means that this key has no spending limit.
        limit = data["limit"]
        if limit is None:
            return None, None
        return _amount(data["limit_remaining"]), _amount(limit)
