"""Local browser session backed by the application and mock upstream services."""

import asyncio
import socket

import pytest
import uvicorn

from app.config import Settings
from app.main import create_app
from tests.fakes import FakeServices


@pytest.fixture
def upstream():
    return FakeServices()


@pytest.fixture
def studio_settings(tmp_path):
    return Settings(tmp_path, "http://ace.invalid", "fake", "fake", "demo/model", "demo", "demo")


@pytest.fixture
async def studio(studio_settings, upstream):
    pw = pytest.importorskip("playwright.async_api", reason="Install the browser test extra to run Chromium tests")
    app = create_app(studio_settings, transport=upstream.transport(), poll_interval=0.05)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", proxy_headers=False))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{sock.getsockname()[1]}"
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    await asyncio.sleep(0.02)
            async with pw.async_playwright() as playwright:
                browser = await playwright.chromium.launch()
                page = await browser.new_page(base_url=url, viewport={"width": 960, "height": 800})
                await page.request.post("/login", form={"username": "demo", "password": "demo"})
                await page.goto("/")
                yield page
                await browser.close()
        finally:
            server.should_exit = True
            await task
