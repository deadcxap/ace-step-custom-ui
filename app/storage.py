import hashlib
import hmac
import json
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from uuid import uuid4

from app.usage import Usage, add_usage


SESSION_SECONDS = 7 * 24 * 60 * 60


class Storage:
    def __init__(self, data_dir: Path, username: str, password: str):
        data_dir.mkdir(parents=True, exist_ok=True)
        self.database = data_dir / "panel.sqlite3"
        self.session_key = hmac.digest(password.encode(), username.encode(), hashlib.sha256)
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS draft (
                    id TEXT PRIMARY KEY, request TEXT NOT NULL, brief TEXT NOT NULL,
                    reference_id TEXT, revision INTEGER NOT NULL DEFAULT 0, created REAL NOT NULL,
                    usage TEXT, missing_reference INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS session (
                    digest BLOB PRIMARY KEY, expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1), autoplay INTEGER NOT NULL,
                    sound TEXT NOT NULL
                );
                INSERT OR IGNORE INTO settings VALUES (1, 0, 'chime');
            """)
            columns = {row["name"] for row in db.execute("PRAGMA table_info(draft)")}
            if "usage" not in columns:
                db.execute("ALTER TABLE draft ADD COLUMN usage TEXT")
            if "missing_reference" not in columns:
                db.execute("ALTER TABLE draft ADD COLUMN missing_reference INTEGER NOT NULL DEFAULT 0")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.database, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def _draft(row):
        brief = json.loads(row["brief"])
        brief.setdefault("instrumental", False)
        return {**dict(row), "brief": brief, "usage": json.loads(row["usage"]) if row["usage"] else None,
                "missing_reference": bool(row["missing_reference"])}

    def drafts(self):
        with self.connect() as db:
            return [self._draft(row) for row in db.execute("SELECT * FROM draft ORDER BY created DESC")]

    def draft(self, draft_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM draft WHERE id = ?", (draft_id,)).fetchone()
            return self._draft(row) if row else None

    def create_draft(self, request, brief, usage: Usage | None = None, *,
                     reference_id: str | None = None, missing_reference: bool = False):
        key = uuid4().hex
        with self.connect() as db:
            db.execute("""
                INSERT INTO draft (id,request,brief,created,usage,reference_id,missing_reference)
                VALUES (?,?,?,?,?,?,?)
            """, (key, request, json.dumps(brief, ensure_ascii=False), time.time(),
                  json.dumps(usage) if usage is not None else None, reference_id, missing_reference))
        return self.draft(key)

    def add_usage(self, key: str, sample: Usage):
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT usage FROM draft WHERE id=?", (key,)).fetchone()
            if row is not None:
                previous = json.loads(row["usage"]) if row["usage"] else None
                total = add_usage(previous, sample)
                db.execute("UPDATE draft SET usage=? WHERE id=?", (json.dumps(total), key))

    def update_draft(self, key, brief, reference_id, revision=None):
        with self.connect() as db:
            count = db.execute("""
                UPDATE draft SET brief=?, reference_id=?, revision=revision+1,
                    missing_reference=CASE WHEN ? IS NOT NULL THEN 0 ELSE missing_reference END
                WHERE id=? AND (? IS NULL OR revision=?)
            """, (json.dumps(brief, ensure_ascii=False), reference_id, reference_id, key, revision, revision)).rowcount
        return self.draft(key) if count else None

    def remove_draft(self, key):
        with self.connect() as db:
            db.execute("DELETE FROM draft WHERE id=?", (key,))

    def settings(self):
        with self.connect() as db:
            row = db.execute("SELECT autoplay,sound FROM settings WHERE id=1").fetchone()
            return {"autoplay": bool(row["autoplay"]), "sound": row["sound"]}

    def save_settings(self, autoplay, sound):
        with self.connect() as db:
            db.execute("UPDATE settings SET autoplay=?, sound=? WHERE id=1", (autoplay, sound))

    def new_session(self):
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.connect() as db:
            db.execute("DELETE FROM session WHERE expires<=?", (now,))
            db.execute("INSERT INTO session VALUES (?,?)", (self.digest(token), now + SESSION_SECONDS))
        return token

    def digest(self, token):
        return hmac.digest(self.session_key, token.encode(), hashlib.sha256)

    def authenticated(self, token):
        if not token or len(token) > 100:
            return False
        with self.connect() as db:
            return db.execute("SELECT 1 FROM session WHERE digest=? AND expires>?",
                              (self.digest(token), time.time())).fetchone() is not None

    def logout(self, token):
        with self.connect() as db:
            db.execute("DELETE FROM session WHERE digest=?", (self.digest(token or ""),))
