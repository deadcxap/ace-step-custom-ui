"""Shared, demand-driven service checks for the stream panel."""

import asyncio
import logging
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

import httpx

from app.clients.openrouter import BASE_URL


logger = logging.getLogger("uvicorn.error.panel.health")
SERVICE_NAMES = {"ace": "ACE-Step", "openrouter": "OpenRouter"}
UNAVAILABLE_AFTER = 4


@dataclass
class Service:
    interval: float
    last_success: float | None = None
    last_check: float | None = None
    failures: int = 0
    detail: str = "Проверяем связь"
    next_check: float = 0
    retry_after: float = 0
    active: int = 0
    revision: int = 0
    probe: asyncio.Task | None = None
    ready_without_probe: bool = False

    def status(self):
        if self.failures >= UNAVAILABLE_AFTER:
            return "red"
        if self.failures or (self.last_success is None and not self.ready_without_probe):
            return "yellow"
        return "green"


class Health:
    def __init__(self, *, clock=time.time, monotonic=time.monotonic):
        self.clock = clock
        self.monotonic = monotonic
        self.services = {"ace": Service(15), "openrouter": Service(60)}
        self.names = dict(SERVICE_NAMES)
        self.probes = {}
        self.retired_probes = set()
        self.drafting_service = ContextVar("drafting_service", default=None)

    @contextmanager
    def drafting(self):
        # A draft can retry a malformed reply after an admin has switched accounts.
        token = self.drafting_service.set(self.services["openrouter"])
        try:
            yield
        finally:
            self.drafting_service.reset(token)

    def configure(self, name, probe, detail, *, ready_without_probe=False):
        previous = self.services[name]
        if previous.probe:
            self.retired_probes.add(previous.probe)
            previous.probe.add_done_callback(self.retired_probes.discard)
            previous.probe.cancel()
        record = self.services[name] = Service(previous.interval, ready_without_probe=ready_without_probe)
        if probe:
            self.probes[name] = probe
        else:
            self.probes.pop(name, None)
            record.detail = detail
            record.failures = 0 if ready_without_probe else UNAVAILABLE_AFTER

    def observe(self, service, error=None, *, http_status: int | None = None):
        record = self.services[service]
        record.revision += 1
        record.last_check = self.clock()
        if error:
            record.failures += 1
            record.detail = error
            status = f" (HTTP {http_status})" if http_status is not None else ""
            if record.failures == 1:
                logger.warning("Первая неудачная проверка связи с %s%s.", self.names[service], status)
            elif record.failures == UNAVAILABLE_AFTER:
                logger.error("%s недоступен после %d неудачных проверок подряд%s.",
                             self.names[service], record.failures, status)
        else:
            if record.failures:
                logger.info("Связь с %s восстановлена. Ошибок подряд было %d.", self.names[service], record.failures)
            record.failures = 0
            record.last_success = record.last_check
            record.detail = "Доступен"
        delay = record.interval
        if service == "openrouter" and record.failures > 3:
            delay = min(300, delay * 2 ** min(4, record.failures - 3))
        record.next_check = self.monotonic() + delay

    def defer(self, service, retry_after):
        try:
            delay = int(retry_after)
        except (ValueError, OverflowError):
            try:
                delay = parsedate_to_datetime(retry_after).timestamp() - self.clock()
            except (TypeError, ValueError, OverflowError, OSError):
                return
        record = self.services[service]
        record.retry_after = max(record.retry_after, self.monotonic() + max(0, delay))

    async def _check(self, service):
        record = self.services[service]
        revision = record.revision
        error = None
        http_status = None
        try:
            await self.probes[service]()
        except httpx.HTTPStatusError as exc:
            http_status = exc.response.status_code
            error = f"Ошибка проверки (HTTP {http_status})"
        except httpx.RequestError:
            error = "Нет ответа сервиса"
        except ValueError as exc:
            error = str(exc)
        finally:
            record.probe = None
        # Prefer ordinary traffic that completed while the probe was in flight.
        if self.services[service] is record and revision == record.revision:
            self.observe(service, error, http_status=http_status)

    def _schedule(self, name, *, confirm=False):
        record = self.services[name]
        # A new approval can verify a previously healthy GPU host that the operator just stopped.
        due = record.retry_after if confirm and not record.failures else max(record.next_check, record.retry_after)
        if (name in self.probes and not record.active and not record.probe and
                self.monotonic() >= due):
            record.probe = asyncio.create_task(self._check(name), name=f"health-{name}")
        return record.probe

    def can_submit(self):
        self._schedule("ace")
        record = self.services["ace"]
        return record.status() == "green" and not record.probe

    async def generation_available(self):
        probe = self._schedule("ace", confirm=True)
        if probe:
            await asyncio.shield(probe)
        return self.can_submit()

    def snapshot(self):
        now = self.clock()
        mono = self.monotonic()
        rows = {"app": {"status": "green", "failures": 0, "last_success": now,
                        "last_check": now, "detail": "Доступно"}}
        for name, record in self.services.items():
            self._schedule(name)
            status, detail = record.status(), record.detail
            if status == "green" and name in self.probes and not record.active and mono > record.next_check + record.interval:
                # A tab reopened after a long break. Wait for fresh evidence.
                status, detail = "yellow", "Обновляем статус"
            rows[name] = {"status": status, "detail": detail, "failures": record.failures,
                          "last_check": record.last_check, "last_success": record.last_success}
        overall = max((row["status"] for row in rows.values()), key=("green", "yellow", "red").index)
        return {"status": overall, "services": rows}

    async def close(self):
        tasks = self.retired_probes | {row.probe for row in self.services.values() if row.probe}
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class ServiceClient(httpx.AsyncClient):
    """Count actual upstream traffic as evidence and postpone redundant probes."""

    def __init__(self, health, **kwargs):
        super().__init__(**kwargs)
        self.health = health

    async def send(self, request, **kwargs):
        if request.extensions.get("runware") or request.extensions.get("balance_request"):
            # Balance reads and Runware CDN responses do not establish generator availability.
            return await super().send(request, **kwargs)
        router = str(request.url).startswith(BASE_URL + "/")
        name = "openrouter" if router else "ace"
        record = self.health.drafting_service.get() if router else None
        record = record or self.health.services[name]
        is_probe = request.extensions.get("health_probe")
        # The public model catalogue does not authenticate the configured key.
        observe = not is_probe and not (router and request.url.path.startswith("/api/v1/models/"))
        record.active += 1
        try:
            response = await super().send(request, **kwargs)
        except httpx.RequestError:
            if observe and self.health.services[name] is record:
                self.health.observe(name, "Нет ответа сервиса")
            raise
        finally:
            record.active -= 1
        if self.health.services[name] is not record:
            return response
        if response.status_code in (429, 503) and (delay := response.headers.get("Retry-After")):
            self.health.defer(name, delay)
        if observe:
            if response.is_success:
                self.health.observe(name)
            elif response.status_code not in (400, 409, 422):
                self.health.observe(name, f"Ошибка сервиса (HTTP {response.status_code})", http_status=response.status_code)
        return response


async def check_endpoint(http, url, key, service):
    response = await http.get(url, headers={"Authorization": f"Bearer {key}"},
                              timeout=4, extensions={"health_probe": True})
    response.raise_for_status()
    try:
        envelope = response.json()
        data = envelope["data"]
        if not isinstance(data, dict) or envelope.get("code", 200) != 200:
            raise ValueError
        if service == "ace" and type(data.get("queue_size")) is not int:
            raise ValueError
        if service == "openrouter" and not isinstance(data.get("label"), str):
            raise ValueError
    except (KeyError, ValueError, TypeError):
        raise ValueError("Сервис вернул неожиданный ответ") from None
