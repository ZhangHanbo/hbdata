"""Only fresh synthetic homes and history stores. Preserve all fixtures."""

import copy
import hashlib
import os
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from hbdata import history, history_queue, history_safety, monitor_bridge
from hbdata import monitor_runtime as runtime
from hbdata.catalog import Problem
from hbdata.history import History
from hbdata.observer import Observer
from hbdata.survey import Survey


@pytest.fixture
def obs(monkeypatch):
    base = Path(__file__).resolve().parents[1] / ".lab"
    assert not base.is_symlink()
    root = base / ("queue-" + uuid4().hex)
    home = root / "home"
    state = root / "ledger"
    state.mkdir(mode=0o700, parents=True)
    for name in ("a", "b"):
        project = home / "projects" / name
        (project / ".git").mkdir(parents=True)
        (project / "data").write_bytes(b"z" * 16384)
    monkeypatch.delenv("HBDATA_HISTORY_ROUNDS", raising=False)
    return Observer(home, state)


def fingerprint(p):
    return hashlib.sha256(p.read_bytes()).digest(), p.stat().st_mtime_ns


def one(data, name="b"):
    return next(p for p in data["projects"] if p["name"] == name)


def inventory(db):
    return {
        table: db.execute(f"SELECT * FROM {table} ORDER BY 1,2").fetchall()
        for table in (
            "samples",
            "points",
            "projects",
            "hb_seen",
            "hb_valid",
            "hb_requests",
            "hb_roots",
            "state",
            "changes",
        )
    }


def test_one_hundred_incremental_rounds_do_not_forget_project_or_budget(obs, monkeypatch):
    source = Survey(obs.home).scan()
    a = one(source, "a")
    b = one(source)
    with closing(History(obs.folder)) as store:
        store.record(copy.deepcopy(source), 100, 100000)
        source.update(sample_type="incremental", measured_projects=[a["id"]])
        for i in range(2, 102):
            a["used_bytes"] += 512
            store.record(copy.deepcopy(source), 100, 100000 + i)
            if i in (99, 100, 101):
                assert store.snapshot(0)["sample_count"] == min(100, i)
        snap = store.snapshot(0)
        assert snap["history_limit"] == 100 and snap["latest_id"] == 101
        assert one(snap)["history"] == []
        assert one(snap)["verification"] == "unchanged"
        assert snap["last_full_scan"] == history.iso(100000)
        store.budget(b["id"], 1)
        source["projects"] = [a]
        for i in range(102, 202):
            store.record(copy.deepcopy(source), 100, 100000 + i)
        before = inventory(store.db)
        rotate = history_queue.rotate

        def fail(db):
            rotate(db)
            assert db.execute("SELECT min(id) FROM samples").fetchone()[0] == 103
            raise RuntimeError("after eviction")

        monkeypatch.setattr(history_queue, "rotate", fail)
        with pytest.raises(RuntimeError, match="after eviction"):
            store.record(copy.deepcopy(source), 100, 100202)
        assert inventory(store.db) == before
    stale = one(obs.snapshot())
    assert stale["last_seen"] == stale["verified_at"] == history.iso(100101)
    assert stale["last_valid_bytes"] == b["used_bytes"] and stale["used_bytes"] is None
    assert stale["limit_bytes"] == 1 and stale["last_valid_level"] == "over"
    assert stale["baseline_bytes"] == b["used_bytes"] and stale["delta_bytes"] is None
    monkeypatch.setattr(history_queue, "rotate", rotate)
    result = obs.request_scan(snapshot=True)["snapshot"]
    assert result["latest_id"] == 202 and one(result)["level"] == "over"
    assert one(result)["delta_bytes"] is None


def test_legacy_120_rounds_roll_once_only_after_success(obs, monkeypatch):
    item = Survey(obs.home).scan()
    with closing(History(obs.folder)) as store:
        with monkeypatch.context() as patch:
            patch.setenv("HBDATA_HISTORY_ROUNDS", "150")
            for i in range(120):
                store.record(copy.deepcopy(item), 10, 100000 + i)
        # Simulate a legacy schema in this brand-new, disposable catalog only.
        with store.db:
            for table in ("hb_valid", "hb_seen", "hb_retired", "hb_requests", "hb_roots"):
                store.db.execute(f"DROP TABLE {table}")
    file = obs.folder / "observations.sqlite"
    before = fingerprint(file)
    first = obs.snapshot()
    assert first["sample_count"] == 120 and first["evict_next"] == 21
    assert first["evict_through"] == history.iso(100020)
    assert before == fingerprint(file)
    rid = str(uuid4())
    result = obs.request_scan(snapshot=True, request_id=rid, base_id=120)["snapshot"]
    assert result["sample_count"] == 100 and result["latest_id"] == 121
    assert result["oldest_at"] == history.iso(100021)
    assert obs.request_scan(snapshot=True, request_id=rid, base_id=120)["snapshot"] == result
    assert obs.snapshot() == result
    with closing(History(obs.folder, readonly=True)) as store:
        assert store.db.execute("SELECT min(sample) FROM points").fetchone()[0] == 22


def test_evicted_retry_and_budget_do_not_consume_slots(obs, monkeypatch):
    monkeypatch.setenv("HBDATA_HISTORY_ROUNDS", "2")
    rid = str(uuid4())
    obs.request_scan(request_id=rid)
    obs.request_scan(request_id=str(uuid4()))
    obs.request_scan(request_id=str(uuid4()))
    s = obs.snapshot()
    for options in ({"request_id": rid}, {"request_id": str(uuid4()), "base_id": 1}):
        with pytest.raises(Problem) as ex:
            obs.request_scan(**options)
        assert ex.value.code == "stale"
    assert obs.snapshot() == s and s["sample_count"] == 2
    assert obs.detail(one(s)["id"], 3)["used_bytes"] == one(s)["used_bytes"]
    with pytest.raises(Problem, match="记录已更新"):
        obs.detail(one(s)["id"], 2)


@pytest.mark.parametrize("reason", ["floor", "cap", "sqlite_full"])
def test_unsaved_refresh_is_ephemeral(obs, monkeypatch, reason):
    original = obs.request_scan(snapshot=True)["snapshot"]
    path = obs.home / "projects/b/data"
    with path.open("ab") as f:
        f.write(b"more" * 65536)
    before = fingerprint(path)
    if reason == "floor":
        monkeypatch.setattr(
            "hbdata.observer.shutil.disk_usage", lambda p: SimpleNamespace(free=1, total=100)
        )
    if reason == "cap":
        monkeypatch.setattr(history_safety, "MAX_DATABASE", 1)
    if reason == "sqlite_full":
        rotate = history_queue.rotate

        def fail_disk(db):
            rotate(db)
            if db.execute("PRAGMA database_list").fetchone()[2]:
                raise sqlite3.OperationalError("database or disk is full")

        monkeypatch.setattr(history_queue, "rotate", fail_disk)
    rid = str(uuid4())
    fresh = obs.request_scan(snapshot=True, request_id=rid, base_id=1)["snapshot"]
    assert fresh["batch_id"] == rid and not fresh["saved"]
    assert fresh["latest_id"] == 1 and fresh["last_scan"] == original["last_scan"]
    assert one(fresh)["used_bytes"] > one(original)["used_bytes"]
    assert one(fresh)["history"] == one(original)["history"]
    assert obs.snapshot() == original and before == fingerprint(path)
    with closing(History(obs.folder, readonly=True)) as store:
        assert not store.db.execute("SELECT 1 FROM hb_requests WHERE request=?", (rid,)).fetchone()


def test_zero_capacity_first_scan_no_catalog(obs, monkeypatch):
    monkeypatch.setattr(
        "hbdata.observer.shutil.disk_usage", lambda p: SimpleNamespace(free=1, total=100)
    )
    s = obs.request_scan(snapshot=True)["snapshot"]
    assert s["latest_id"] == 0 and not s["saved"] and s["last_scan"] is None
    assert one(s)["used_bytes"] > 0 and s["disk"]["free_bytes"] == 1
    assert not (obs.folder / history_safety.DB).exists()


def test_compact_summary_and_selective_detail(obs, monkeypatch):
    obs.request_scan()
    before = one(obs.snapshot())
    monkeypatch.setattr(history, "INLINE_LIMIT", 1)
    compact = obs.snapshot()
    assert compact["compact"] and all(not p["roots"] and not p["history"] for p in compact["projects"])
    assert obs.detail(before["id"], 1) == dict(before, latest_id=1)
    monkeypatch.setattr(runtime, "MAX_REPLY", 10)
    with pytest.raises(Problem) as error:
        runtime.encode_reply(compact)
    assert error.value.code == "response_limit"


def test_confirmed_recovery_leaves_original_pair_untouched(obs):
    s = obs.request_scan(snapshot=True)["snapshot"]
    pid = one(s)["id"]
    obs.budget(pid, 987)
    good = obs.snapshot()
    path = obs.folder / history_safety.DB
    journal = obs.folder / history_safety.JOURNAL
    script = """
import os,sqlite3,sys
db=sqlite3.connect(sys.argv[1])
db.executescript("PRAGMA journal_mode=PERSIST; PRAGMA synchronous=FULL; PRAGMA cache_size=2; BEGIN IMMEDIATE; UPDATE projects SET custom_limit=1; UPDATE samples SET metadata=zeroblob(131072)")
assert db.in_transaction
os._exit(0)
"""
    subprocess.run([sys.executable, "-IB", "-c", script, str(path)], timeout=10, check=True)
    kept = [fingerprint(p) for p in (path, journal)]
    for action in (obs.snapshot, obs.request_scan, lambda: obs.budget(pid, 2)):
        with pytest.raises(Problem) as exc:
            action()
        assert exc.value.code == "recovery_required"
    with pytest.raises(Problem):
        obs.recover(False)
    assert obs.recover(True) == {"ok": True}
    assert obs.snapshot() == good
    obs.request_scan()
    assert one(obs.snapshot())["limit_bytes"] == 987
    assert kept == [fingerprint(p) for p in (path, journal)]


def test_supervisor_timeout_and_host_bound_cancel(obs, monkeypatch):
    first = obs.request_scan(snapshot=True)["snapshot"]
    monkeypatch.setenv("HBDATA_SCAN_ENTRIES_PER_SECOND", "1")
    monkeypatch.setenv("HBDATA_SCAN_SECONDS", "1")
    with pytest.raises(Problem) as ex:
        runtime.supervised(obs)
    assert ex.value.code == "timeout"
    monkeypatch.setenv("HBDATA_SCAN_SECONDS", "5")
    request = str(uuid4())
    with ThreadPoolExecutor(max_workers=1) as pool:
        job = pool.submit(runtime.supervised, obs, request_id=request)
        until = time.monotonic() + 2
        while not runtime.running(obs.folder) and time.monotonic() < until:
            time.sleep(0.01)
        assert obs.snapshot()["scanning"]
        with pytest.raises(Problem):
            obs.cancel(str(uuid4()))
        with pytest.raises(Problem, match="退出"):
            runtime.supervised(obs)
        assert obs.cancel(request) == {"ok": True}
        with pytest.raises(Problem) as ex:
            job.result(timeout=6)
        assert ex.value.code == "cancelled"
    assert obs.snapshot() == first
    monkeypatch.delenv("HBDATA_SCAN_ENTRIES_PER_SECOND")
    assert runtime.supervised(obs, snapshot=True)["snapshot"]["latest_id"] == 2


def test_reject_malformed_control_messages():
    for body in (
        {"op": "cancel"},
        {"op": "cancel", "request_id": "*"},
        {"op": "recover", "confirm": 1},
        {"op": "recover", "confirm": False},
        {"op": "detail", "project_id": "not-valid"},
        {"op": "scan", "base_id": True, "snapshot": True, "request_id": str(uuid4())},
    ):
        with pytest.raises(ValueError):
            monitor_bridge.operation(body)


def test_drop_reply_channel_stops_one_shot_worker(obs, monkeypatch):
    start = obs.request_scan(snapshot=True)["snapshot"]
    monkeypatch.setenv("HBDATA_SCAN_ENTRIES_PER_SECOND", "1")
    monkeypatch.setenv("HBDATA_SCAN_SECONDS", "5")
    read, write = os.pipe()
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            job = pool.submit(runtime.supervised, obs, response_fd=write)
            until = time.monotonic() + 2
            while not runtime.running(obs.folder) and time.monotonic() < until:
                time.sleep(0.01)
            assert runtime.running(obs.folder)
            os.close(read)
            read = None
            with pytest.raises(Problem) as exc:
                job.result(timeout=4)
            assert exc.value.code == "cancelled"
            assert not runtime.running(obs.folder)
    finally:
        if read is not None:
            os.close(read)
        os.close(write)
    assert obs.snapshot() == start


def test_supervisor_memory_guard_stops_without_advancing(obs, monkeypatch):
    before = obs.request_scan(snapshot=True)["snapshot"]
    monkeypatch.setenv("HBDATA_SCAN_ENTRIES_PER_SECOND", "1")
    monkeypatch.setenv("HBDATA_SCAN_SECONDS", "10")
    monkeypatch.setattr(runtime, "_rss", lambda pid: 2**32)
    with pytest.raises(Problem, match="内存上限"):
        runtime.supervised(obs)
    assert not runtime.running(obs.folder)
    assert obs.snapshot() == before


def test_no_verifiable_projects_never_advance_queue(obs, monkeypatch):
    before = obs.request_scan(snapshot=True)["snapshot"]
    original = Survey.scan

    def inaccessible(self):
        report = original(self)
        for p in report["projects"]:
            p["complete"] = False
        return report

    monkeypatch.setattr(Survey, "scan", inaccessible)
    with pytest.raises(Problem, match="无法核实"):
        obs.request_scan(snapshot=True)
    assert obs.snapshot() == before


def test_recovery_failure_before_activation_never_switches_to_a_bad_copy(obs, monkeypatch):
    obs.request_scan()
    root = obs.folder
    # A newly prepared interrupted generation cannot become active on a read.
    incomplete = root / "restored-0000000000000001"
    incomplete.mkdir(mode=0o700)
    (incomplete / history_safety.DB).write_bytes(b"not a database")
    assert history_safety.active(root) == root
    with pytest.raises(Problem, match="无需回滚"):
        obs.recover(True)
    assert obs.snapshot()["latest_id"] == 1


def test_real_page_limit_rolls_back_then_previews_when_new_round_is_large(obs, monkeypatch):
    before = obs.request_scan(snapshot=True)["snapshot"]
    file = obs.folder / history_safety.DB
    size = file.stat().st_size

    def usage(path):
        # The data and state folders need not report the same free space.
        free = history_safety.RESERVE + size + 2 * 1024**2 if path == obs.folder else 1024**3
        return SimpleNamespace(free=free, total=4 * 1024**3)

    monkeypatch.setattr(history_safety.shutil, "disk_usage", usage)
    report = Survey(obs.home).scan()
    report["warnings"].append("x" * 2**21)
    report["sample_type"] = "full"
    monkeypatch.setattr(Survey, "scan", lambda self: report)
    assert history_safety.capacity(obs.folder) == 1024**2
    after = obs.request_scan(snapshot=True)["snapshot"]
    assert not after["saved"] and after["latest_id"] == before["latest_id"]
    assert obs.snapshot() == before
    assert file.stat().st_size <= 1024**2


def test_nearly_full_disk_never_starts_schema_creation(obs, monkeypatch):
    usage = SimpleNamespace(free=history_safety.RESERVE + 65536, total=1024**3)
    monkeypatch.setattr(history_safety.shutil, "disk_usage", lambda _: usage)
    response = obs.request_scan(snapshot=True)["snapshot"]
    assert not response["saved"]
    assert not (obs.folder / history_safety.DB).exists()
    assert obs.snapshot()["sample_count"] == 0
