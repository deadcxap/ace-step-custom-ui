import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.login_throttle import LoginThrottle, PANEL_LIMIT, SOURCE_LIMIT, WINDOW_SECONDS
from tests.test_web import panel


def test_source_limit_reopens_when_earliest_failure_expires():
    now = 10.0
    throttle = LoginThrottle(lambda: now)
    for attempt in range(SOURCE_LIMIT):
        assert throttle.retry_after("streamer") == 0
        throttle.record_failure("streamer")
        now += 1

    assert throttle.retry_after("streamer") == WINDOW_SECONDS - SOURCE_LIMIT
    assert throttle.retry_after("other") == 0
    now = 10.0 + WINDOW_SECONDS - 0.25
    assert throttle.retry_after("streamer") == 1
    now += 0.25
    assert throttle.retry_after("streamer") == 0


def test_panel_limit_survives_individual_successes():
    now = 0.0
    throttle = LoginThrottle(lambda: now)
    for attempt in range(PANEL_LIMIT):
        source = str(attempt)
        assert throttle.retry_after(source) == 0
        throttle.record_failure(source)
        throttle.record_success(source)

    assert throttle.retry_after("new") == WINDOW_SECONDS
    now += WINDOW_SECONDS
    assert throttle.retry_after("new") == 0


def test_success_resets_only_the_same_source():
    throttle = LoginThrottle()
    for _ in range(SOURCE_LIMIT - 1):
        throttle.record_failure("first")
        throttle.record_failure("second")
    throttle.record_success("first")

    for source in ("first", "second"):
        assert throttle.retry_after(source) == 0
        throttle.record_failure(source)

    assert throttle.retry_after("first") == 0
    assert throttle.retry_after("second") > 0


@pytest.mark.parametrize("trusted_proxy", [False, True])
def test_login_uses_verified_client_address_and_recovers(tmp_path, upstream, monkeypatch, trusted_proxy):
    now = 0.0
    monkeypatch.setattr("app.web.LoginThrottle", lambda: LoginThrottle(lambda: now))
    monkeypatch.setattr("app.login_throttle.SOURCE_LIMIT", 1)
    app = ProxyHeadersMiddleware(panel(tmp_path, upstream).app, trusted_hosts=["testclient"] if trusted_proxy else [])
    first = {"X-Forwarded-For": "192.0.2.1"}
    second = {"X-Forwarded-For": "192.0.2.2"}
    credentials = {"username": "streamer", "password": "test-password"}
    with TestClient(app, follow_redirects=False) as client:
        assert client.post("/login", data={**credentials, "password": "typo"}, headers=first).status_code == 401
        blocked = client.post("/login", data=credentials, headers=first)
        assert blocked.status_code == 429
        assert blocked.headers["retry-after"] == str(WINDOW_SECONDS)
        assert "Слишком много попыток входа" in blocked.text
        assert "set-cookie" not in blocked.headers
        assert client.post("/login", data=credentials, headers=second).status_code == (303 if trusted_proxy else 429)
        now += WINDOW_SECONDS
        assert client.post("/login", data=credentials, headers=first).status_code == 303
