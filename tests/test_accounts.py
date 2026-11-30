import hashlib
import hmac
import sqlite3
import time

import pytest

from app.storage import AccountConflict, Storage
from tests.test_web import login, panel


def test_operator_management_enforces_roles_and_revokes_sessions(tmp_path, upstream):
    with panel(tmp_path, upstream) as client:
        users = "/api/admin/users"
        assert client.get(users).status_code == 401
        login(client)
        owner = client.cookies.get("ace_session")
        body = {"username": "Алиса", "password": "first-pass"}
        response = client.post(users, json=body)
        assert response.status_code == 201
        created = response.json()
        assert created == {"username": "Алиса", "is_admin": False, "id": created["id"]}
        assert client.get(users).json()["users"] == [
            {"id": "admin", "username": "streamer", "is_admin": True}, created]
        assert client.post(users, json=body).status_code == 409
        assert client.post(users, json={**body, "username": "streamer"}).status_code == 409
        assert client.post(users, json={**body, "is_admin": True}).status_code == 422
        assert client.delete(users + "/admin").status_code == 409

        def switch(token):
            client.cookies.clear()
            client.cookies.set("ace_session", token)

        client.cookies.clear()
        assert client.post("/login", data=body).status_code == 303
        operator = client.cookies.get("ace_session")
        assert client.get("/admin").status_code == 403
        assert client.get(users).status_code == 403
        assert client.post(users, json=body).status_code == 403
        stale = client.get("/api/state", headers={"X-Studio-Id": "admin"})
        assert stale.status_code == 409 and stale.headers["X-Studio-Changed"] == "1"
        assert client.get("/api/state", headers={"X-Studio-Id": created["id"]}).is_success

        switch(owner)
        route = users + "/" + created["id"]
        assert client.patch(route, json={"password": "updated-pass"}).is_success
        switch(operator)
        assert client.get("/api/state").status_code == 401
        assert client.post("/login", data=body).status_code == 401
        client.cookies.clear()
        assert client.post("/login", data={**body, "password": "updated-pass"}).status_code == 303
        new_session = client.cookies.get("ace_session")
        switch(owner)
        assert client.delete(route).is_success
        replacement = client.post(users, json=body).json()
        assert replacement["id"] != created["id"]
        switch(new_session)
        assert client.get("/api/state").status_code == 401


def test_legacy_admin_session_playback_and_drafts_remain_in_admin_studio(tmp_path):
    token = "existing-random-operator-cookie"
    key = hmac.digest(b"old-pass", b"owner", hashlib.sha256)
    with sqlite3.connect(tmp_path / "panel.sqlite3") as db:
        db.execute("CREATE TABLE session (digest BLOB PRIMARY KEY, expires REAL NOT NULL)")
        db.execute("INSERT INTO session VALUES (?,?)", (hmac.digest(key, token.encode(), hashlib.sha256), time.time() + 3600))
        db.execute("CREATE TABLE settings (id INTEGER PRIMARY KEY, autoplay INTEGER, sound TEXT)")
        db.execute("INSERT INTO settings VALUES (1,1,'bell')")
        db.execute("""CREATE TABLE draft (id TEXT PRIMARY KEY, request TEXT, brief TEXT,
                   reference_id TEXT, revision INTEGER DEFAULT 0, created REAL)""")
        db.execute("""INSERT INTO draft(id,request,brief,reference_id,created)
                   VALUES ('v1','legacy','{}','ref1',1)""")
    store = Storage(tmp_path, "owner", "old-pass")
    assert store.session_user(token) == {"id": "admin", "username": "owner", "is_admin": True}
    assert store.settings() == {"autoplay": True, "sound": "bell"}
    assert store.draft("v1")["request"] == "legacy"
    alice = store.for_user("alice")
    assert alice.drafts() == [] and alice.draft("v1") is None
    assert alice.update_draft("v1", {}, None) is None
    alice.remove_draft("v1")
    assert store.draft("v1")
    assert alice.settings() == {"autoplay": False, "sound": "chime"}
    alice.save_settings(False, "off")
    own = alice.create_draft("private", {}, reference_id="ref2")
    reopened = Storage(tmp_path, "owner", "old-pass")
    assert reopened.draft(own["id"]) is None
    assert reopened.for_user("alice").settings()["sound"] == "off"
    assert reopened.settings()["sound"] == "bell"
    assert reopened.all_draft_reference_ids() == {"ref1", "ref2"}
    reopened.remove_consumed_drafts([own["id"]])
    assert reopened.for_user("alice").draft(own["id"]) is None
    assert Storage(tmp_path, "owner", "new-external-password").session_user(token) is None


def test_superadmin_overrides_keep_current_login_and_restore_external_credentials(tmp_path):
    store = Storage(tmp_path, "external", "external-password")
    retained = store.login("external", "external-password")
    other = store.login("external", "external-password")

    def change(changes):
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            store.require_admin_session(db, retained)
            store.set_admin_overrides(db, changes, keep_token=retained)
            return store.admin_overrides(db)

    override = {"ADMIN_USERNAME": "local-owner", "ADMIN_PASSWORD": "local-long-password"}
    assert change(override) == {"ADMIN_USERNAME": "local-owner", "ADMIN_PASSWORD": True}
    assert store.session_user(retained)["username"] == "local-owner"
    assert store.session_user(other) is None
    assert store.login("external", "external-password") is None
    with pytest.raises(AccountConflict):
        store.create_user(retained, "external", "operator-password")
    made = store.create_user(retained, "operator", "operator-password")
    with pytest.raises(AccountConflict):
        change({"ADMIN_USERNAME": "operator"})
    assert store.session_user(retained)["username"] == "local-owner"
    operator = store.login("operator", "operator-password")

    without_env = Storage(tmp_path, "", "")
    assert without_env.login("local-owner", "local-long-password")
    assert without_env.session_user(operator)["id"] == made["id"]
    with pytest.raises(ValueError), without_env.connect() as db:
        without_env.set_admin_overrides(db, {"ADMIN_PASSWORD": None})
    with store.connect() as db:
        row = db.execute("SELECT password_hash FROM account WHERE id=?", (made["id"],)).fetchone()
        assert isinstance(row[0], bytes) and b"operator-password" not in row[0]
    assert change({"ADMIN_USERNAME": None, "ADMIN_PASSWORD": None}) == {}
    assert store.login("local-owner", "local-long-password") is None
    assert store.login("external", "external-password")
    assert store.session_user(operator)["id"] == made["id"]
