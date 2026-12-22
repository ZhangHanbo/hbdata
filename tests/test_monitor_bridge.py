"""An SSH client can select an operation but never a URL, key, or local path."""

import fcntl
import os
from pathlib import Path
from uuid import uuid4

import pytest

from hbdata import monitor_bridge as bridge
from hbdata import monitor_session as state
from hbdata.catalog import Problem
from hbdata.survey import Survey


@pytest.fixture
def home(monkeypatch):
    base = Path(__file__).resolve().parents[1] / ".lab"
    assert not base.is_symlink()
    root = base / f"bridge-{uuid4().hex}"
    root.mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(Path, "home", lambda: root)
    monkeypatch.setattr(state.sys, "platform", "linux")
    return root


def test_linux_scope_and_private_state(home):
    with pytest.raises(FileNotFoundError):
        state.state_folder(create=False)
    folder = state.state_folder()
    assert folder == home / ".hbdata-observer"
    assert folder.stat().st_mode & 0o077 == 0
    (home / "anaconda3/envs/example/.git").mkdir(parents=True)
    (home / "projects/app").mkdir(parents=True)
    rows = Survey(home).scan()
    assert [p["name"] for p in rows["projects"]] == ["app"]
    assert any(p["kind"] == "shared" and p["path"] == str(home / "anaconda3") for p in rows["other"])
    folder.chmod(0o755)
    with pytest.raises(Problem):
        state.state_folder()


@pytest.mark.parametrize(
    "payload",
    [
        {"op": "stop"},
        {"op": "snapshot", "path": "/stop"},
        {"op": "scan", "path": "/"},
        {"op": "budget", "project_id": "prj_" + "a" * 24, "limit_bytes": True},
        {"op": "budget", "project_id": "prj_" + "a" * 24, "limit_bytes": 0},
        {"op": "budget", "project_id": "../escape", "limit_bytes": None},
    ],
)
def test_no_arbitrary_commands(payload):
    with pytest.raises(ValueError):
        bridge.operation(payload)


def test_refresh_is_explicit_and_does_not_use_session_or_network(home, monkeypatch):
    import socket

    monkeypatch.setattr(
        socket, "create_connection", lambda *a, **kw: pytest.fail("unexpected network request")
    )
    folder = state.state_folder()
    (folder / "session.json").write_text("obsolete")
    before = bridge.exchange({"op": "snapshot"})
    assert before["sample_count"] == 0 and before["last_scan"] is None
    assert not (folder / "observations.sqlite").exists()
    project = home / "projects/app"
    project.mkdir(parents=True)
    assert bridge.exchange({"op": "scan"}) == {"scanning": False}
    first = bridge.exchange({"op": "snapshot"})
    assert first["sample_count"] == 1 and first["last_scan"]
    db = folder / "observations.sqlite"
    mtime = db.stat().st_mtime_ns
    (project / "addition").write_bytes(os.urandom(8192))
    for _ in range(3):
        assert bridge.exchange({"op": "snapshot"}) == first
    assert db.stat().st_mtime_ns == mtime
    pid = first["projects"][0]["id"]
    assert bridge.exchange({"op": "budget", "project_id": pid, "limit_bytes": 1024}) == {"ok": True}
    changed = bridge.exchange({"op": "snapshot"})
    assert changed["sample_count"] == 1 and changed["last_scan"] == first["last_scan"]
    assert changed["projects"][0]["limit_bytes"] == 1024
    assert bridge.exchange({"op": "scan"}) == {"scanning": False}
    second = bridge.exchange({"op": "snapshot"})
    assert second["sample_count"] == 2
    assert second["projects"][0]["used_bytes"] > first["projects"][0]["used_bytes"]
    assert second["projects"][0]["limit_bytes"] == 1024


def test_conflict_or_failed_scan_preserves_the_previous_sample(home, monkeypatch):
    (home / "projects/test").mkdir(parents=True)
    bridge.exchange({"op": "scan"})
    first = bridge.exchange({"op": "snapshot"})
    with state.private_file(state.state_folder() / "refresh.lock", os.O_RDWR, "r+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(Problem) as error:
            bridge.exchange({"op": "scan"})
        assert error.value.code == "busy"
        assert bridge.exchange({"op": "snapshot"}) == first

    def failure(self):
        raise OSError("disk unavailable")

    monkeypatch.setattr(Survey, "scan", failure)
    with pytest.raises(OSError):
        bridge.exchange({"op": "scan"})
    assert bridge.exchange({"op": "snapshot"}) == first
