import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    ace_url: str
    ace_key: str = field(repr=False)
    router_key: str = field(repr=False)
    model: str
    username: str
    password: str = field(repr=False)
    effort: str = "low"

    @classmethod
    def from_env(cls):
        required = ("ACE_API_URL", "ACE_API_KEY", "OPENROUTER_API_KEY",
                    "OPENROUTER_MODEL", "ADMIN_USERNAME", "ADMIN_PASSWORD")
        missing = [name for name in required if not os.environ.get(name)]
        if missing:
            raise RuntimeError("Заполните настройки контейнера: " + ", ".join(missing))
        url, ace_key, router_key, model, username, password = (os.environ[name] for name in required)
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.hostname or parts.username or parts.query or parts.fragment:
            raise RuntimeError("Проверьте адрес ACE_API_URL.")
        return cls(
            Path(os.environ.get("DATA_DIR", "data")).resolve(), url.rstrip("/"), ace_key,
            router_key, model, username, password, os.getenv("OPENROUTER_REASONING_EFFORT") or "low",
        )
