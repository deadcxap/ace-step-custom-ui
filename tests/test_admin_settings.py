import base64
import io
import json

import pytest
from PIL import Image

from tests.test_web import login, panel


SETTINGS = "/api/admin/settings"


def test_external_brand_and_catalog_can_be_edited_and_restored(tmp_path, upstream, monkeypatch):
    monkeypatch.setenv("PROJECT_NAME", "Название из контейнера")
    monkeypatch.setenv("PROJECT_CAPTION", "Прямой эфир")
    monkeypatch.setenv("REQUEST_EXAMPLES", json.dumps(["Из окружения"]))
    with panel(tmp_path, upstream) as client:
        assert client.get(SETTINGS).status_code == 401
        assert "Название из контейнера" in client.get("/login").text
        login(client)
        initial = client.get(SETTINGS).json()
        assert initial["fields"]["PROJECT_NAME"] == {"source": "external", "value": None}
        assert initial["catalog"]["examples"] == ["Из окружения"]
        changes = {"PROJECT_NAME": "Студия <в эфире>", "PROJECT_CAPTION": "", "THEME": "system",
                   "STYLE_CATALOG": {"vocal": [], "instrumental": []}, "REQUEST_EXAMPLES": []}
        assert client.patch(SETTINGS, json={"changes": changes}).is_success
        page = client.get("/").text
        assert 'data-theme="system"' in page and "Студия &lt;в эфире&gt;" in page and "Прямой эфир" not in page
    with panel(tmp_path, upstream) as client:
        login(client)
        saved = client.get(SETTINGS).json()
        assert saved["catalog"] == {"examples": [], "styles": {"vocal": [], "instrumental": []}}
        for name, value in changes.items():
            assert saved["fields"][name] == {"source": "override", "value": value}
        restored = client.patch(SETTINGS, json={"changes": dict.fromkeys(changes)}).json()
        assert restored == initial


def test_accent_overrides_persist_and_reset_independently(tmp_path, upstream, monkeypatch):
    light, dark = "ACCENT_COLOR_LIGHT", "ACCENT_COLOR_DARK"
    monkeypatch.setenv(light, "#016c42")
    monkeypatch.delenv(dark, raising=False)
    with panel(tmp_path, upstream) as client:
        login(client)
        fields = client.get(SETTINGS).json()["fields"]
        assert fields[light] == {"source": "external", "value": None}
        assert fields[dark]["source"] == "default"
        assert fields[dark]["value"].lower() == "#ffbd68"
        saved = client.patch(SETTINGS, json={"changes": {light: "#8356A5", dark: "#89caff"}})
        assert saved.is_success
    with panel(tmp_path, upstream) as client:
        login(client)
        fields = client.get(SETTINGS).json()["fields"]
        assert fields[light]["source"] == fields[dark]["source"] == "override"
        assert fields[light]["value"].lower() == "#8356a5"
        assert fields[dark]["value"].lower() == "#89caff"
        reset = client.patch(SETTINGS, json={"changes": {light: None}}).json()["fields"]
        assert reset[light] == {"source": "external", "value": None}
        assert reset[dark] == fields[dark]
        assert "#016c42" in client.get("/").text.lower()


def test_global_form_is_atomic_and_secrets_are_write_only(tmp_path, upstream):
    with panel(tmp_path, upstream) as client:
        login(client)
        before = client.get(SETTINGS).json()
        assert client.post("/api/admin/users", json={"username": "artist", "password": "for-artist"}).is_success
        invalid = {"OPENROUTER_MODEL": "example/different", "PROJECT_NAME": "Изменение", "ADMIN_USERNAME": "artist"}
        assert client.patch(SETTINGS, json={"changes": invalid}).status_code == 409
        assert client.get(SETTINGS).json() == before
        private = {"ACE_API_KEY": "new-ace-secret", "OPENROUTER_API_KEY": "new-router-secret",
                   "ADMIN_PASSWORD": "updated-super-secret"}
        result = client.patch(SETTINGS, json={"changes": private})
        assert result.is_success
        for key, raw in private.items():
            assert result.json()["fields"][key] == {"source": "override", "value": None}
            assert raw not in result.text
        assert client.get("/admin").status_code == 200
        assert all(raw not in client.get("/").text for raw in private.values())
        assert client.patch(SETTINGS, json={"changes": {"DATA_DIR": "/elsewhere"}}).status_code == 422


@pytest.mark.parametrize("changes", [
    {"THEME": "invalid"}, {"PROJECT_NAME": "  "}, {"REQUEST_EXAMPLES": [""]},
    {"ACCENT_COLOR_LIGHT": "ffffff"}, {"ACCENT_COLOR_DARK": "#abc"},
    {"ACCENT_COLOR_LIGHT": "#12345678"}, {"ACCENT_COLOR_DARK": "blue"},
    {"ACCENT_COLOR_LIGHT": "#00gg11"}, {"ACCENT_COLOR_DARK": 123456},
    {"STYLE_CATALOG": {"vocal": [{"name": "Жанр", "presets": []}], "instrumental": []}},
    {"PROJECT_LOGO": "data:image/svg+xml;base64,PHN2Zy8+"}, {"PROJECT_LOGO": "data:image/png;base64,invalid"},
])
def test_bad_admin_input_preserves_saved_preferences(tmp_path, upstream, changes):
    with panel(tmp_path, upstream) as client:
        login(client)
        assert client.patch(SETTINGS, json={"changes": {"PROJECT_CAPTION": "Прежняя"}}).is_success
        assert client.patch(SETTINGS, json={"changes": {**changes, "PROJECT_CAPTION": "Новая"}}).status_code == 400
        assert "Прежняя" in client.get("/").text


def test_logo_accepts_decodable_bounded_images_and_recovers_from_invalid_env(tmp_path, upstream, monkeypatch):
    monkeypatch.setenv("PROJECT_LOGO", "broken")
    def logo(width):
        buffer = io.BytesIO()
        Image.new("RGB", (width, 2)).save(buffer, "PNG")
        return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    with panel(tmp_path, upstream) as client:
        login(client)
        assert client.patch(SETTINGS, json={"changes": {"PROJECT_LOGO": logo(2049)}}).status_code == 400
        valid = logo(8)
        assert client.patch(SETTINGS, json={"changes": {"PROJECT_LOGO": valid}}).is_success
        client.post("/logout")
        assert valid in client.get("/login").text
