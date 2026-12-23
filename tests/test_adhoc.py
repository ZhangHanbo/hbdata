"""Synthetic restart, commit and transport contracts for on-demand scans."""

import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from hbdata import journal, monitor_bridge
from hbdata.catalog import Problem
from hbdata.history import History
from hbdata.monitor import create_monitor_app
from hbdata.observer import Observer
from hbdata.scan_index import ScanIndex
from hbdata.survey import Survey


@pytest.fixture
def case(monkeypatch):
    root = Path(__file__).resolve().parents[1] / ".lab"
    assert not root.is_symlink()
    home = root / f"fast-check-{uuid4().hex}"
    (home / "Library/Application Support").mkdir(mode=0o700, parents=True)
    state = home / ".test-state"
    state.mkdir(mode=0o700)
    for name in ("aa", "bb"):
        folder = home / "projects" / name
        (folder / ".git").mkdir(parents=True)
        (folder / "out").write_bytes(b"a" * 8192)
    monkeypatch.delenv("HBDATA_FORCE_FULL", raising=False)
    return home, state


def run(case, request_id=None):
    return Observer(*case).request_scan(snapshot=True, request_id=request_id)["snapshot"]


def find(snapshot, name="aa"):
    return next(p for p in snapshot["projects"] if p["name"] == name)


def test_reopen_no_remeasure_and_append_without_directory_time_change(case, monkeypatch):
    home, state = case
    before = run(case)
    path = home / "projects" / "aa" / "out"
    parent_time = path.parent.stat().st_mtime_ns
    changes = set()
    monkeypatch.setattr(journal, "collect", lambda *_: ({"cursor": 42}, changes.copy(), None))
    still = run(case)
    assert still["roots_read"] == 0 and still["sample_count"] == 2
    assert find(still)["verification"] == "unchanged"
    assert find(still)["history"] == find(before)["history"]
    with path.open("ab") as f:
        f.write(os.urandom(16384))
    assert path.parent.stat().st_mtime_ns == parent_time
    changes.add(str(path))
    after = run(case)
    assert after["roots_read"] == 1
    assert find(after)["used_bytes"] > find(still)["used_bytes"]
    assert find(after, "bb")["verification"] == "unchanged"
    assert find(after)["verification"] == "measured"
    assert Observer(home, state).snapshot() == after


def test_journal_loss_and_forced_full(case, monkeypatch):
    run(case)
    monkeypatch.setattr(journal, "collect", lambda *_: ({}, None, "history gap"))
    s = run(case)
    assert s["fallback_reason"] == "history gap" and s["roots_read"] == 2
    monkeypatch.setenv("HBDATA_FORCE_FULL", "1")
    assert run(case)["sample_type"] == "full"


def test_legacy_snapshot_does_not_migrate_on_read(case):
    home, state = case
    with closing(History(state)) as h:
        h.record(Survey(home).scan(), 1200, observed=1000)
        with h.db:
            for table in ("hb_requests", "hb_valid", "hb_roots"):
                h.db.execute(f"DROP TABLE {table}")
    before = (state / "observations.sqlite").stat().st_mtime_ns
    obs = Observer(home, state)
    s = obs.snapshot()
    assert s["batch_id"] == "legacy-1"
    assert (state / "observations.sqlite").stat().st_mtime_ns == before
    (home / "projects" / "aa").rename(home / ".hidden-project")
    updated = run(case)
    assert find(updated)["last_valid_bytes"] == find(s)["used_bytes"]
    assert find(updated)["verified_at"] == find(s)["last_complete"]
    assert find(updated)["level"] == "unknown" and find(updated)["used_bytes"] is None


def test_request_retry_and_stale_batch_do_not_duplicate(case):
    rid = str(uuid4())
    first = run(case, rid)
    assert first["batch_id"] == rid and run(case, rid) == first
    second = run(case, str(uuid4()))
    with pytest.raises(Problem, match="批次"):
        run(case, rid)
    assert Observer(*case).snapshot() == second


def test_transaction_interruption_rolls_back_cursor_and_points(case, monkeypatch):
    _home, state = case
    first = run(case)
    original = ScanIndex.commit

    def fail(self, db, sample):
        original(self, db, sample)
        raise RuntimeError("simulated interruption")

    monkeypatch.setattr(ScanIndex, "commit", fail)
    with pytest.raises(RuntimeError):
        run(case)
    assert Observer(*case).snapshot() == first
    with closing(sqlite3.connect(state / "observations.sqlite")) as db:
        assert db.execute("select count(*) from hb_requests").fetchone()[0] == 1
        assert (
            json.loads(db.execute("select body from state where key='incremental'").fetchone()[0])[
                "sample"
            ]
            == 1
        )
    monkeypatch.setattr(ScanIndex, "commit", original)
    assert run(case)["sample_count"] == 2


def test_old_writer_and_bad_index_force_rebuild(case, monkeypatch):
    home, state = case
    run(case)
    monkeypatch.setattr(journal, "collect", lambda *_: ({}, set(), None))
    with closing(History(state)) as h:
        h.record(Survey(home).scan(), 123)
    assert run(case)["roots_read"] == 2
    with closing(sqlite3.connect(state / "observations.sqlite")) as db, db:
        db.execute("update hb_roots set body='{'")
    assert run(case)["roots_read"] == 2
    assert run(case)["roots_read"] == 0


def test_budget_kept_on_missing_recovery(case):
    home, _ = case
    s = run(case)
    row = find(s)
    obs = Observer(*case)
    obs.budget(row["id"], 1)
    before = run(case)
    (home / "projects" / "aa").rename(home / ".unavailable")
    missing = run(case)
    project = find(missing)
    assert missing["pending_count"] == 1 and missing["verified_count"] == 1
    assert project["last_valid_level"] == "over"
    assert project["verified_at"] == find(before)["verified_at"]
    assert project["verification"] == "pending" and project["delta_bytes"] is None
    (home / ".unavailable").rename(home / "projects" / "aa")
    recovered = run(case)
    assert find(recovered)["limit_bytes"] == 1 and find(recovered)["level"] == "over"
    assert recovered["pending_count"] == 0


def test_all_missing_retains_snapshot(case):
    before = run(case)
    home, _ = case
    (home / "projects").rename(home / ".old")
    with pytest.raises(Problem) as error:
        run(case)
    assert error.value.code == "unavailable"
    assert Observer(*case).snapshot() == before


def test_api_snapshot_and_legacy_shape(case):
    token = uuid4().hex
    with TestClient(
        create_monitor_app(Observer(*case), token, "sandbox"), base_url="http://127.0.0.1:9876"
    ) as client:
        client.headers.update({"Authorization": "Bearer " + token, "X-HBData-Request": "1"})
        api = "/api/v1/monitor/scan"
        params = {"request_id": str(uuid4()), "snapshot": "true"}
        data = client.post(api, params=params, json={}).json()
        assert data["snapshot"]["batch_id"] == params["request_id"]
        assert data == client.post(api, params=params, json={}).json()
        assert client.post(api, json={}).json() == {"scanning": False}
        assert client.post(api, params={"request_id": "relative/path"}, json={}).status_code == 422


@pytest.mark.parametrize(
    "payload",
    [
        {"op": "scan", "request_id": "bad", "snapshot": True},
        {"op": "scan", "snapshot": False, "request_id": str(uuid4())},
        {"op": "scan", "snapshot": True, "request_id": str(uuid4()), "home": "/"},
    ],
)
def test_bridge_rejects_unrecognised_payloads(payload):
    with pytest.raises(ValueError):
        monitor_bridge.operation(payload)


@pytest.mark.skipif(sys.platform != "darwin", reason="FSEvents replay")
def test_actual_mac_write_not_lost_by_immediate_reopen(case):
    home, _ = case
    last = run(case)
    for _ in range(5):
        with (home / "projects" / "aa" / "out").open("ab") as f:
            f.write(os.urandom(32768))
        after = run(case)
        assert find(after)["used_bytes"] > find(last)["used_bytes"]
        last = after
