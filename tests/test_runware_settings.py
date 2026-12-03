import asyncio
import hashlib
import json
from dataclasses import replace

import httpx
import pytest
from fastapi import HTTPException

from app.config import RUNWARE_API_URL, RUNWARE_MODEL, Settings
from app.main import create_app
from tests.test_queue import BRIEF


ALT = "https://studio.example.test/api"


def offline_app(settings):
    def offline(request):
        raise AssertionError(f"Unexpected {request.method} during a configuration change")

    return create_app(settings, transport=httpx.MockTransport(offline), poll_interval=60)


def settings(directory, **kwargs):
    return Settings(directory, "", "", "", "", "admin", "local-test-password", **kwargs)


async def test_separately_saved_endpoints_never_inherit_another_hosts_credentials(tmp_path):
    config = settings(tmp_path, runware_key="external-key", music_engine="runware")
    app = offline_app(config)
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        await runtime.update({"RUNWARE_API_URL": ALT})
        assert runtime.runware_client is None and not app.state.health.can_submit()
        assert "ключ" in runtime.runware_issue
        await runtime.update({"RUNWARE_API_KEY": "saved-key", "RUNWARE_MODEL": "cloud:ace@v2"})
        cloud = runtime.runware_client
        assert app.state.queue.engine_client is cloud and await app.state.health.generation_available()
        assert (cloud.url, cloud.key, cloud.model) == (ALT, "saved-key", "cloud:ace@v2")
        assert runtime.snapshot()["RUNWARE_API_KEY"] == {"source": "override", "value": None}
        with app.state.store.connect() as db:
            ciphertext, = db.execute("SELECT value FROM global_override WHERE name='RUNWARE_API_KEY'").fetchone()
            assert "saved-key" not in ciphertext and ALT not in ciphertext
        await runtime.update({"RUNWARE_API_URL": "https://STUDIO.example.TEST:443/other-path"})
        assert runtime.runware_client.key == "saved-key"
        await runtime.update({"RUNWARE_API_URL": None})
        assert runtime.runware_client is None

    app = offline_app(config)
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        assert runtime.runware_client is None
        await runtime.update({"RUNWARE_API_URL": ALT})
        assert runtime.runware_client.key == "saved-key"
        await runtime.update({"RUNWARE_API_KEY": None})
        assert runtime.runware_client is None
        await runtime.update({"RUNWARE_API_URL": None, "RUNWARE_MODEL": None})
        cloud = runtime.runware_client
        assert (cloud.url, cloud.key, cloud.model) == (RUNWARE_API_URL, "external-key", RUNWARE_MODEL)


async def test_bound_key_is_rechecked_after_container_url_changes(tmp_path):
    config = settings(tmp_path, runware_url=ALT, runware_key="a")
    app = offline_app(config)
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        assert app.state.queue.engine_name == "ace_step" and runtime.runware_client.url == ALT
        await runtime.update({"RUNWARE_API_KEY": "b"})
    app = offline_app(replace(config, runware_url="https://another.example.test/api"))
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        assert runtime.runware_client is None
        await runtime.update({"RUNWARE_API_KEY": "b"})  # Explicitly supply the same secret to its new recipient.
        assert runtime.runware_client.url == "https://another.example.test/api"
        assert runtime.runware_client.key == "b"
        await runtime.update({"RUNWARE_API_URL": "https://another.example.test:8443/api"})
        assert runtime.runware_client is None


async def test_invalid_external_endpoint_stays_disabled_until_admin_repairs_it(tmp_path):
    app = offline_app(settings(tmp_path, runware_url="invalid", runware_key="original", music_engine="runware"))
    async with app.router.lifespan_context(app):
        runtime = app.state.runtime
        assert runtime.runware_client is None and not app.state.health.can_submit()
        with pytest.raises(ValueError):
            await runtime.update({"RUNWARE_API_KEY": "replacement"})
        await runtime.update({"RUNWARE_API_URL": RUNWARE_API_URL})
        assert runtime.runware_client is None
        await runtime.update({"RUNWARE_API_KEY": "replacement"})
        assert runtime.runware_client.key == "replacement" and app.state.health.can_submit()


async def test_paid_queue_keeps_approved_model_and_billing_account_after_restart(tmp_path):
    config = settings(tmp_path, runware_key="initial", music_engine="runware")
    app = offline_app(config)
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
        queue = app.state.queue
        queue.enqueue("song", "cloud song", BRIEF)
        identity = queue.required_configuration()["configuration_id"]
        await app.state.runtime.update({"RUNWARE_MODEL": "changed:model@v1"})
        queue.enqueue("later", "another song", BRIEF)
        with queue._db() as db:
            models = [json.loads(r["payload"])[0]["model"] for r in db.execute("SELECT payload FROM jobs ORDER BY seq")]
        assert models == [RUNWARE_MODEL, "changed:model@v1"]
        for update in ({"RUNWARE_API_KEY": "other"}, {"RUNWARE_API_URL": ALT, "RUNWARE_API_KEY": "new-key"}):
            with pytest.raises(HTTPException) as rejection:
                await app.state.runtime.update(update)
            assert rejection.value.status_code == 409
        assert app.state.runtime.runware_client.key == "initial"

    app = offline_app(replace(config, runware_key="other"))
    async with app.router.lifespan_context(app):
        queue = app.state.queue
        assert queue.configuration_id != identity
        await queue._step()
        assert queue.state()[0]["status"] == "queued"
        await app.state.runtime.update({"RUNWARE_API_KEY": "initial"})
        assert queue.configuration_id == identity


@pytest.mark.parametrize("engine_on_upgrade", ["runware", "ace_step"])
async def test_legacy_endpoint_only_pin_migrates_to_the_existing_billing_account(tmp_path, engine_on_upgrade):
    config = settings(tmp_path, runware_key="original", music_engine="runware")
    app = offline_app(config)
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0)
        queue = app.state.queue
        queue.enqueue("song", "pre-upgrade cloud song", BRIEF)
        with queue._db() as db:
            db.execute("UPDATE jobs SET ace_config=?", (hashlib.sha256(RUNWARE_API_URL.encode()).hexdigest(),))

    app = offline_app(replace(config, music_engine=engine_on_upgrade))
    async with app.router.lifespan_context(app):
        queue = app.state.queue
        assert queue.required_configuration()["configuration_id"] == app.state.runtime.runware_client.configuration_id
        with pytest.raises(HTTPException) as rejection:
            await app.state.runtime.update({"MUSIC_ENGINE": "runware", "RUNWARE_API_KEY": "different-account"})
        assert rejection.value.status_code == 409
        await app.state.runtime.update({"MUSIC_ENGINE": "runware"})
        assert queue._next()[1]  # Ready for its first paid submission under the original configuration.
