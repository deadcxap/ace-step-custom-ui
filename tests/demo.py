"""Run the panel on loopback with in-memory upstreams and disposable local data."""

from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn

from app.config import Settings
from app.main import create_app
from tests.fakes import FakeServices


def main():
    with TemporaryDirectory(prefix="ace-panel-demo-") as directory:
        config = Settings(Path(directory), "http://ace.invalid", "fake", "fake", "demo/model", "demo", "demo")
        app = create_app(config, transport=FakeServices().transport(), poll_interval=2.5)
        uvicorn.run(app, host="127.0.0.1", port=8765, proxy_headers=False)


if __name__ == "__main__":
    main()
