#!/usr/bin/env bash
# Run from the checkout root against a locally built production image.
set -eu

image=${1:?expected a production image}
volumes=()
cleanup() {
    for volume in "${volumes[@]}"; do docker volume rm "$volume" >/dev/null; done
}
trap cleanup EXIT

for platform in Docker Unraid; do
    volume=$(docker volume create)
    volumes+=("$volume")
    run=(docker run --rm --network none -v "$volume:/data")
    if [[ $platform == Unraid ]]; then
        # Model an existing nobody:users share and an unrelated user's file.
        "${run[@]}" --user 0:0 --entrypoint sh "$image" -ec \
            'chown 99:100 /data; chmod 0755 /data; touch /data/existing; chmod 0600 /data/existing'
        run+=(-e HOST_OS=Unraid)
    fi

    for phase in write restart; do
        "${run[@]}" -i \
            --mount "type=bind,source=$PWD/tests/fakes.py,target=/srv/panel/fakes.py,readonly" \
            "$image" python - "$phase" <<'PY'
import os
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient
from app.config import Settings
from app.main import create_app
from fakes import FakeServices

data = Path("/data")
unraid = os.environ.get("HOST_OS") == "Unraid"
assert os.geteuid() == (99 if unraid else 10001)
if unraid:
    assert os.getegid() == 100
config = Settings(data, "http://ace.invalid", "fake", "fake", "demo/model", "demo", "demo")
settings = {"autoplay": True, "sound": "bell"}
with TestClient(create_app(config, transport=FakeServices().transport(), poll_interval=0.05)) as panel:
    assert panel.post("/login", data={"username": "demo", "password": "demo"}, follow_redirects=False).status_code == 303
    page = panel.get("/").raise_for_status()
    assert 'id="song-catalog"' in page.text
    if sys.argv[1] == "write":
        saved = panel.patch("/api/admin/settings", json={"changes": {
            "ACE_API_KEY": "mock-replacement", "PROJECT_NAME": "Test studio"}}).raise_for_status().json()
        assert saved["fields"]["ACE_API_KEY"] == {"source": "override", "value": None}
        panel.post("/api/admin/users", json={"username": "artist", "password": "test-artist"}).raise_for_status()
        panel.put("/api/settings", json=settings).raise_for_status()
        draft = panel.post("/api/drafts", json={"request": "Demo song"}).raise_for_status().json()
        panel.post(f"/api/drafts/{draft['id']}/approve", json={"brief": draft["brief"]}).raise_for_status()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            jobs = panel.get("/api/state").json()["jobs"]
            if jobs and jobs[0]["status"] in {"ready", "failed"}:
                break
            time.sleep(0.05)
    assert "Test studio" in panel.get("/admin").raise_for_status().text
    assert (data / ".private/settings.key").stat().st_mode & 0o777 == 0o600
    state = panel.get("/api/state").raise_for_status().json()
    assert state["settings"] == settings and [job["status"] for job in state["jobs"]] == ["ready"]
    panel.get(f"/api/audio/{state['jobs'][0]['id']}").raise_for_status()
    assert panel.post("/login", data={"username": "artist", "password": "test-artist"}, follow_redirects=False).status_code == 303
    assert panel.get("/api/state").raise_for_status().json()["jobs"] == []
    assert panel.get("/api/admin/settings").status_code == 403
if unraid:
    assert (data.stat().st_uid, data.stat().st_gid, data.stat().st_mode & 0o777) == (99, 100, 0o755)
    existing = (data / "existing").stat()
    assert (existing.st_uid, existing.st_gid, existing.st_mode & 0o777) == (0, 0, 0o600)
    for path in data.rglob("*"):
        if path.name != "existing":
            assert (path.stat().st_uid, path.stat().st_gid) == (99, 100), path
PY
    done
    if [[ $platform == Unraid ]]; then
        # A different Unix user in the share's group can edit the finished media.
        "${run[@]}" --user 12001:100 "$image" sh -ec '
            test "$(id -u):$(id -g)" = 12001:100
            set -- /data/tracks/*.mp3
            test -s "$1"
            : >> "$1"
            touch /data/tracks/share-write-test
        '
    fi
done
