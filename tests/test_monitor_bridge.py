"""An SSH client can select an operation but never a URL, key, or local path."""

import json
import os
from pathlib import Path
from unittest.mock import Mock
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


def test_bridge_keeps_session_private(home, monkeypatch):
    folder = state.state_folder()
    instance = "a" * 36
    cfg = {"port": 44321, "token": "x" * 48, "instance": instance}
    with state.private_file(folder / "session.json", os.O_CREAT | os.O_WRONLY, "w") as stream:
        json.dump(cfg, stream)
    client = Mock()
    monkeypatch.setattr(bridge.http.client, "HTTPConnection", client)
    conn = client.return_value

    def reply(data):
        r = Mock(status=200, will_close=False)
        r.read.return_value = json.dumps(data).encode()
        return r

    conn.getresponse.return_value = reply({"instance": "wrong"})
    with pytest.raises(ValueError):
        bridge.exchange({"op": "snapshot"})
    assert conn.request.call_count == 1
    conn.request.assert_called_once_with("GET", "/api/v1/monitor/health")
    for op in ["snapshot", "scan", "budget"]:
        conn.getresponse.side_effect = [reply({"instance": instance}), reply({"ok": True})]
        payload = {"op": op}
        if op == "budget":
            payload.update(project_id="prj_" + "0" * 24, limit_bytes=None)
        assert json.loads(bridge.exchange(payload)) == {"ok": True}
        method, url, body, headers = conn.request.call_args.args
        client.assert_called_with("127.0.0.1", 44321, timeout=8)
        assert conn.auto_open == 0
        assert headers["Authorization"] == "Bearer " + cfg["token"]
        if op == "snapshot":
            assert (method, url, body) == ("GET", "/api/v1/monitor", None)
        else:
            assert (method, url) == ("POST", "/api/v1/monitor/" + op)
            assert json.loads(body) == {k: v for k, v in payload.items() if k != "op"}
    conn.getresponse.side_effect = [reply({"instance": instance}), reply(cfg)]
    with pytest.raises(ValueError):
        bridge.exchange({"op": "snapshot"})
