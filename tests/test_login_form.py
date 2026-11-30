import pytest
from fastapi import HTTPException, Request
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.web import MAX_LOGIN_BYTES, read_login_credentials
from tests.test_web import panel


def test_signed_out_file_requests_never_enter_the_form_parser(tmp_path, upstream, monkeypatch):
    def unexpected_form(*args, **kwargs):
        pytest.fail("The file parser was called before login")

    monkeypatch.setattr(Request, "form", unexpected_form)
    with panel(tmp_path, upstream) as client:
        for path, status in (("/login", 415), ("/api/references", 401)):
            response = client.post(path, files={"file": ("clip.wav", b"")})
            assert response.status_code == status
            assert "set-cookie" not in response.headers


@pytest.mark.parametrize(("media_type", "size", "status"), [
    (b"multipart/form-data; boundary=form", 0, 415),
    (b"application/x-www-form-urlencoded", MAX_LOGIN_BYTES + 1, 413),
])
async def test_login_headers_are_checked_before_reading_the_body(media_type, size, status):
    request = Request({"type": "http", "headers": [
        (b"content-type", media_type),
        (b"content-length", str(size).encode()),
    ]})
    with pytest.raises(HTTPException) as rejection:
        await read_login_credentials(request)
    assert rejection.value.status_code == status


async def test_login_size_limit_counts_streamed_bytes_without_content_length(monkeypatch):
    monkeypatch.setattr("app.web.MAX_LOGIN_BYTES", 20)
    chunks = iter([b"username=test", b"&password=test"])

    async def receive():
        return {"type": "http.request", "body": next(chunks), "more_body": True}

    request = Request({"type": "http", "headers": [
        (b"content-type", b"application/x-www-form-urlencoded"),
    ]}, receive)
    with pytest.raises(HTTPException) as rejection:
        await read_login_credentials(request)
    assert rejection.value.status_code == 413


def test_login_accepts_only_the_two_credential_fields(tmp_path, upstream):
    credentials = {"username": "Стример +", "password": "Раз & два+три"}
    config = Settings(tmp_path, "http://ace.test", "test", "test", "test/model", **credentials)
    with TestClient(create_app(config, transport=upstream.transport()), follow_redirects=False) as client:
        response = client.post("/login", data={**credentials, "extra": "1"})
        assert response.status_code == 422
        assert "set-cookie" not in response.headers
        response = client.post("/login", data=credentials)
        assert response.status_code == 303
