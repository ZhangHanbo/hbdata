"""The passive monitor is tested only against freshly created synthetic directories."""

from __future__ import annotations

import copy
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from hbdata.catalog import GiB, Problem
from hbdata.events import DirectoryEvents
from hbdata.history import History, chart, trends
from hbdata.monitor import create_monitor_app
from hbdata.observer import Observer
from hbdata.survey import Survey
from hbdata.usage import allocation, measure, partitions


@pytest.fixture
def sample():
    lab = Path(__file__).resolve().parents[1] / ".lab"
    assert not lab.is_symlink()
    case = lab / f"monitor-{uuid4().hex}"
    root = case / "home"
    parent = root / "projects" / "main"
    child = parent / "nested"
    external = root / ".local/share/main"
    state = case / "monitor-state"
    for p in (parent / ".git", child / ".git", external, state):
        p.mkdir(parents=True)
    for d in (parent, child, external):
        (d / "file").write_bytes(os.urandom(16 * 1024))
    return root, parent, child, external, state


def test_partitions_without_alias_or_parent_double_charge(sample):
    _root, parent, child, external, _ = sample
    source = parent / "file"
    os.link(source, parent / "second")
    (parent / "alias").symlink_to(external)
    f = source.stat()
    counted = measure(parent, {str(child)})
    assert counted.files == 2
    assert counted.links == {f.st_ino: f.st_blocks * 512}
    assert not measure(parent / "alias", set()).present
    assert partitions(map(str, [])) == {}
    rows = {str(p): {"kind": "project", "project_id": p.name} for p in (parent, child)}
    assert partitions(rows)[str(parent)] == {str(child)}
    os.link(source, child / "other")
    all_readings = {str(parent): counted, str(child): measure(child, set())}
    shared = allocation(rows, all_readings)
    assert shared["bytes"] == f.st_blocks * 512
    assert rows[str(parent)]["bytes"] == counted.allocated


def test_initial_scan_and_uncached_increment(sample):
    root, parent, child, _external, _ = sample
    old = {p: (p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*")}
    survey = Survey(root)
    report = survey.scan()
    now = {p: (p.stat().st_ino, p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*")}
    assert old == now
    projects = {p["name"]: p for p in report["projects"]}
    assert set(projects) == {"main", "nested"}
    assert projects["nested"]["parent_id"] == projects["main"]["id"]
    assert projects["main"]["external_bytes"] >= 16384
    assert projects["main"]["code_bytes"] == measure(parent, {str(child)}).allocated
    (child / "increment").write_bytes(os.urandom(40960))
    changed = survey.scan(dirty={str(child / "increment")})
    assert changed["roots_read"] == 1
    full = Survey(root).scan()
    assert changed["projects"] == full["projects"]
    assert changed["other"] == full["other"]
    assert {p["name"]: p["used_bytes"] for p in changed["projects"]}["main"] == projects["main"][
        "used_bytes"
    ]


def test_policy_and_scope_history(sample):
    home, _parent, _, external, state = sample
    survey = Survey(home)
    store = History(state)
    try:
        first = survey.scan()
        store.record(first, 50 * GiB, 100000)
        row = next(p for p in store.snapshot(900)["projects"] if p["name"] == "main")
        pid = row["id"]
        limit = row["limit_bytes"]
        assert limit == row["baseline_bytes"] + 5 * GiB
        assert row["delta_bytes"] is None and row["forecast_days"] is None
        size = row["used_bytes"]

        def get():
            return next(p for p in store.snapshot(900)["projects"] if p["id"] == pid)

        for value, level in [(size * 5 // 4, "warning"), (size, "over"), (None, "normal")]:
            store.budget(pid, value)
            assert get()["level"] == level
        with pytest.raises(Problem):
            store.budget(pid, False)
        with pytest.raises(Problem):
            store.budget("bad", 42)
        (external / "second").write_bytes(os.urandom(65536))
        store.record(survey.scan(), 50 * GiB, 100900)
        assert get()["limit_bytes"] == limit and get()["delta_bytes"] >= 65536
        store.budget(pid, size)
        store.close()
        store = History(state)
        assert get()["level"] == "over" and get()["budget_source"] == "custom"
        other = copy.deepcopy(first)
        later = next(p for p in other["projects"] if p["id"] == pid)
        later["roots"] = [r for r in later["roots"] if r["kind"] != "external"]
        store.record(other, 50 * GiB, 101800)
        assert not get()["complete"] and get()["level"] == "unknown"
        assert get()["delta_bytes"] is None and get()["history"][-1]["bytes"] is None
        other["projects"] = [p for p in other["projects"] if p["id"] != pid]
        store.record(other, 50 * GiB, 102700)
        assert get()["used_bytes"] is None
        store.record(survey.scan(), 50 * GiB, 103600)
        assert get()["delta_bytes"] is None and get()["level"] == "over"
        with pytest.raises(Problem):
            store.record(first, 50 * GiB, 100000)
        assert store.snapshot(900)["sample_count"] == 5
    finally:
        store.close()


def test_trends_dont_invent_history():
    data = [(i * 900, i * 2, "same") for i in range(97)]
    assert trends(data[:-1], 900)["delta_day_bytes"] is None
    assert trends(data, 900)["daily_rate"] == 192
    assert trends(data, 900)["delta_day_bytes"] == 192
    assert trends(data + [(100000, None, "same")], 900)["delta_bytes"] is None
    assert trends(data + [(87300, 500, "different")], 900)["delta_bytes"] is None
    assert trends(data + [(100000, 501, "same")], 900)["delta_bytes"] is None
    sparse = chart([(x, None if x == 150 else x) for x in range(2000)])
    assert (150, None) in sparse and len(sparse) <= 160 and sparse[-1] == (1999, 1999)


def test_passive_app_has_no_managed_store_routes(sample):
    root, _, _, _, state = sample
    observer = Observer(root, state, watch=False)
    token = uuid4().hex
    with TestClient(
        create_monitor_app(observer, token, "test"), base_url="http://127.0.0.1:9876"
    ) as client:
        api = "/api/v1/monitor"
        assert client.get("/monitor").status_code == 200
        assert client.get(api).status_code == 401
        client.headers.update({"Authorization": "Bearer " + token})
        assert client.get(api, headers={"Host": "elsewhere"}).status_code == 403
        assert client.get(api, headers={"Origin": "http://localhost:3333"}).status_code == 403
        assert client.post(api + "/scan", json={}).status_code == 403
        client.headers.update({"X-HBData-Request": "1"})
        for _ in range(200):
            response = client.get(api).json()
            if response["sample_count"]:
                break
            time.sleep(0.02)
        assert len(response["projects"]) == 2
        pid = response["projects"][0]["id"]
        payload = {"project_id": pid, "limit_bytes": 120}
        assert client.post(api + "/budget", json={**payload, "extra": True}).status_code == 422
        assert client.post(api + "/budget", json=payload).status_code == 200
        assert client.get(api).json()["projects"][0]["level"] == "over"
        assert client.post(api + "/scan", json={}).status_code == 200
        for method in [
            "projects.register",
            "maintenance.quarantine",
            "maintenance.restore",
            "assets.import_tree",
        ]:
            assert client.post("/api/v1/" + method, json={}).status_code in (404, 405)
        assert not (state / "catalog.sqlite").exists()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS only")
def test_native_event_received(sample):
    _, parent, _, _, _ = sample
    signal = threading.Event()

    def notify(paths):
        if paths and any(Path(p) == parent for p in paths):
            signal.set()

    watch = DirectoryEvents([parent], notify)
    try:
        assert watch.start()
        subprocess.run(["/usr/bin/touch", str(parent / "observer-test")], check=True)
        assert signal.wait(timeout=8)
    finally:
        watch.close()


def test_incremental_refresh_does_not_create_unmeasured_samples(sample):
    home, _, nested, _, state = sample
    survey = Survey(home)
    store = History(state)
    try:
        store.record(survey.scan(), 50 * GiB, 100000)
        (nested / "another").write_bytes(os.urandom(8096))
        store.record(survey.scan(dirty={str(nested)}), 50 * GiB, 100101)
        by_name = {p["name"]: p for p in store.snapshot(900)["projects"]}
        assert len(by_name["main"]["history"]) == 1
        assert len(by_name["nested"]["history"]) == 2
        assert by_name["nested"]["delta_bytes"] > 0
        assert by_name["main"]["delta_bytes"] is None
    finally:
        store.close()


def test_tool_layouts_and_reclassification_preserve_history(sample):
    home, _, _, _, state = sample
    for path in (
        "catkin_ws/src/robot/.git",
        "catkin_ws/build/generated/.git",
        "catkin_ws/devel/pkg/.git",
        "go/pkg/mod/dependency/.git",
        "go/src/myapp/.git",
        "cap-providers-lab/uv-cache/archive-v0/pkg/.git",
        "cap-providers-lab/wheelhouse",
        "gems/gems/ruby-tool/.git",
    ):
        (home / path).mkdir(parents=True)
    store = History(state)
    try:
        first = Survey(home).scan()
        projects = {p["name"]: p for p in first["projects"]}
        assert set(projects) == {"main", "nested", "robot", "myapp", "ruby-tool"}
        old_id = projects["ruby-tool"]["id"]
        store.record(first, 300 * GiB, 100000)
        (home / "gems/specifications").mkdir()
        for i in range(2):
            report = Survey(home).scan()
            shared = {p["path"] for p in report["other"] if p["kind"] == "shared"}
            assert {
                str(home / name)
                for name in (
                    "catkin_ws/build",
                    "catkin_ws/devel",
                    "go/pkg/mod",
                    "gems",
                    "cap-providers-lab",
                )
            } <= shared
            store.record(report, 300 * GiB, 101000 + i * 1000)
            snapshot = store.snapshot(900)
            assert {p["name"] for p in snapshot["projects"]} == {"main", "nested", "robot", "myapp"}
            assert not snapshot["warnings"]
        assert (
            store.db.execute("SELECT COUNT(*) FROM points WHERE project=?", (old_id,)).fetchone()[0]
            == 2
        )
        assert (
            store.db.execute(
                "SELECT used FROM points WHERE project=? AND sample=1", (old_id,)
            ).fetchone()[0]
            is not None
        )
    finally:
        store.close()
