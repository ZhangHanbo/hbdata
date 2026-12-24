"""Regression cases only use retained synthetic data under a fresh private test root."""

import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest

from hbdata import backup, storage
from hbdata.catalog import Problem
from hbdata.engine import Engine


class Case:
    def __init__(self, root):
        self.root = root
        self.db = Engine(root / "source")
        self.projects = {}
        for pid in ("a", "b"):
            self.projects[pid] = self.admin("projects.register", project_id=pid)
            self.data(pid).mkdir()
            (self.data(pid) / "seed").write_bytes(b"x" * 100)

    def data(self, pid):
        return Path(self.projects[pid]["inbox"]) / "tree"

    def admin(self, op, **kwargs):
        return self.db.execute(self.db.admin_token, op, kwargs)

    def call(self, pid, op, **kwargs):
        return self.db.execute(self.projects[pid]["token"], op, {"project_id": pid, **kwargs})

    def begin(self, pid="a", key="begin", n=10):
        return self.call(pid, "runs.begin", request_id=key, reserve_bytes=n)

    def put(self, pid="a", key="seed", public=False):
        return self.admin(
            "assets.import_tree", project_id=pid, name=key, request_id=key, source="tree", public=public
        )

    def restart(self):
        self.db.close()
        self.db = Engine(self.root / "source")


@pytest.fixture
def c(managed_volume):
    lab = Path(__file__).resolve().parents[1] / ".lab"
    assert not lab.is_symlink()
    root = lab / f"managed-{uuid4().hex}"
    managed_volume(root)
    root.mkdir(mode=0o700, parents=True)
    case = Case(root)
    try:
        yield case
    finally:
        case.db.close()


def failure(code):
    return pytest.raises(Problem, check=lambda exc: exc.code == code)


def test_stage_lost_reply_legacy_lookup_and_restart(c):
    job = c.begin()
    rid = job["run_id"]
    params = {"run_id": rid, "name": "series"}
    first = c.call("a", "outputs.stage", **params)
    assert c.call("a", "outputs.stage", **params) == first
    assert c.call("a", "outputs.stage", **params, request_id="once") == first
    c.restart()
    assert c.call("a", "outputs.stage", **params, request_id="once") == first
    with failure("conflict"):
        c.call("a", "outputs.stage", run_id=rid, name="other", request_id="once")
    with failure("not_found"):
        c.call("b", "outputs.pending", run_id=rid)
    pending = c.call("a", "outputs.pending", run_id=rid)["items"]
    assert [row["stage_id"] for row in pending] == [first["stage_id"]]
    c.call("a", "outputs.abort", stage_id=first["stage_id"])
    c.admin("runs.reconcile", project_id="a", run_id=rid, status="cancelled")
    c.db.close()
    backup.backup(c.root / "source", c.root / "verified")


def test_preserve_unavailable_remote_delivery(c):
    rid = c.begin()["run_id"]
    hid = c.call("a", "handoffs.prepare", run_id=rid, backend="ssh", target="host", attempt_id="a")[
        "handoff_id"
    ]
    c.call("a", "handoffs.record", handoff_id=hid, status="submitted")
    c.call("a", "handoffs.record", handoff_id=hid, status="completed", receipt="a" * 64)
    with failure("forbidden"):
        c.call("a", "handoffs.preserve", handoff_id=hid, reason="unavailable")
    row = c.admin("handoffs.preserve", project_id="a", handoff_id=hid, reason="unavailable")
    assert row["status"] == "preserved" and row["receipt"] == "a" * 64
    with failure("protected"):
        c.call("a", "runs.finish", run_id=rid)
    c.call("a", "runs.finish", run_id=rid, status="failed")
    c.db.close()
    backup.backup(c.root / "source", c.root / "backup")
    backup.restore(c.root / "backup", c.root / "restored")
    with closing(Engine(c.root / "restored")) as restored:
        assert restored.handoff("a", hid)["receipt"] == "a" * 64


def test_recovery_copy_keeps_pending_evidence_and_healthy_project(c):
    asset = c.put("b")
    rid = c.begin()["run_id"]
    pending = c.call("a", "outputs.stage", run_id=rid, name="pending")
    (c.root / "source" / "runs" / rid / "work" / "tmp").write_bytes(b"abc")
    c.db.close()
    with pytest.raises(backup.RecoveryError):
        backup.backup(c.root / "source", c.root / "normal")
    snap = backup.backup(c.root / "source", c.root / "rescue", recovery_only=True)
    assert snap["recovery_only"]
    with pytest.raises(backup.RecoveryError):
        backup.restore(c.root / "rescue", c.root / "denied")
    report = backup.restore(c.root / "rescue", c.root / "restored", snap["sha256"], recovery_only=True)
    assert report["recovery_only"] and report["paused"]
    with closing(Engine(c.root / "restored")) as restored:
        assert restored.verify("b", asset["version_id"])["verified"]
        assert restored.job("a", rid)["status"] == "unknown"
        assert restored.pending("a", rid)["items"][0]["stage_id"] == pending["stage_id"]
        row = restored.execute(
            restored.admin_token,
            "runs.reconcile",
            {"project_id": "a", "run_id": rid, "status": "running"},
        )
        assert (row["accounted_bytes"], row["reserved_bytes"]) == (3, 7)


def test_incomplete_project_root_does_not_break_healthy_overview(c):
    c.db.sql(
        "INSERT INTO projects SELECT 'lost','lost','credential',overrides,created_at FROM projects WHERE project_id='a'"
    )
    overview = c.admin("overview")
    assert {p["project_id"] for p in overview["projects"]} == {"a", "b"}
    assert overview["project_errors"] == [{"project_id": "lost", "code": "unsafe_path"}]
    c.db.close()
    with pytest.raises(backup.RecoveryError, match="lost"):
        backup.backup(c.root / "source", c.root / "bad")
    assert not (c.root / "bad").exists()


def test_invalid_association_stops_restore_before_marker(c, monkeypatch):
    c.put()
    c.db.close()
    backup.backup(c.root / "source", c.root / "copy")
    original = backup._paths

    def break_rebase(db, old, tree, new=None):
        original(db, old, tree, new)
        if new:
            db.execute("UPDATE assets SET project_id='missing'")

    monkeypatch.setattr(backup, "_paths", break_rebase)
    with pytest.raises(backup.RecoveryError):
        backup.restore(c.root / "copy", c.root / "bad")
    assert not (c.root / "bad" / ".hbdata-v1").exists()


def test_missing_registered_object_never_rebuilt_for_free(c, monkeypatch):
    (c.data("a") / "seed").write_bytes(b"p" * 131072)
    entry = storage.scan(c.data("a"))["files"][0]
    c.db.sql("INSERT INTO objects VALUES(?,?,?)", "a", entry["sha256"], entry["size"])
    monkeypatch.setattr(c.db, "disk", lambda: {"available_bytes": 32768})
    with failure("integrity"):
        c.put()
    assert not list((c.root / "source/objects").iterdir())
    assert not c.db.scalar("SELECT count(*) FROM intents")


def test_missing_at_ingest_is_not_recreated(c, monkeypatch):
    c.put()
    original = storage.ingest

    def divert(source, store, *args, **kwargs):
        return original(source, c.root / "empty", *args, **kwargs)

    monkeypatch.setattr(storage, "ingest", divert)
    with failure("storage"):
        c.put(key="repeat")
    assert not [f for f in (c.root / "empty").rglob("*") if f.is_file()]


def test_full_copy_growth_replacement_and_restore(c, monkeypatch):
    monkeypatch.setattr(storage, "_clone", lambda *_: False)
    version = c.put(public=True)["version_id"]
    view = c.call("b", "assets.materialize", version_id=version, request_id="view", writable=True)
    assert view["charged_bytes"] == 100
    preview = c.admin("policies.preview", project_id="b", changes={"limit_bytes": 150})
    c.admin("policies.confirm", preview_id=preview["preview_id"])
    path = Path(view["path"])
    (path / "more").write_bytes(b"n" * 90)
    assert c.call("b", "budget.status")["used_bytes"] == 190
    with failure("quota"):
        c.begin("b", n=50)
    (path / "seed").write_bytes(b"r" * 40)
    assert c.call("b", "budget.status")["used_bytes"] == 130
    c.db.close()
    backup.backup(c.root / "source", c.root / "snap")
    backup.restore(c.root / "snap", c.root / "restored")
    with closing(Engine(c.root / "restored")) as restored:
        replay = restored.materialize("b", version, "view", True)
        (Path(replay["path"]) / "extra").write_bytes(b"z" * 30)
        assert (
            restored.execute(restored.admin_token, "budget.status", {"project_id": "b"})["used_bytes"]
            == 160
        )


def test_a_failure_cannot_interrupt_b_during_ingest(c, monkeypatch):
    entered, other, failed, resume = [threading.Event() for _ in range(4)]
    orig = storage.ingest

    def gate(source, *args, **kwargs):
        if source == c.data("a"):
            entered.set()
            assert other.wait(4)
            raise OSError("synthetic")
        other.set()
        assert resume.wait(4)
        return orig(source, *args, **kwargs)

    def a():
        with failure("io_error"):
            c.put()
        failed.set()

    monkeypatch.setattr(storage, "ingest", gate)
    with ThreadPoolExecutor(3) as pool:
        first = pool.submit(a)
        assert entered.wait(2)
        second = pool.submit(c.put, "b")
        try:
            assert failed.wait(2)
            assert c.db.scalar("SELECT status FROM intents WHERE project_id='b'") == "pending"
        finally:
            resume.set()
        assert second.result(timeout=2)["charged_bytes"] == 100
        first.result(timeout=2)
    assert c.db.scalar("SELECT status FROM intents WHERE project_id='a'") == "interrupted"


def test_slow_view_allows_other_heartbeat_and_overview(c, monkeypatch):
    job = c.begin("b")
    obj = c.put()
    view = c.call("a", "assets.materialize", version_id=obj["version_id"], request_id="view")
    entered = threading.Event()
    resume = threading.Event()
    original = storage.view_bytes

    def delay(path, *args, **kwargs):
        if path == Path(view["path"]):
            entered.set()
            assert resume.wait(5)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(storage, "view_bytes", delay)
    with ThreadPoolExecutor(3) as pool:
        slow = pool.submit(c.call, "a", "budget.status")
        assert entered.wait(2)
        try:
            heartbeat = pool.submit(c.call, "b", "runs.heartbeat", run_id=job["run_id"])
            overview = pool.submit(c.admin, "overview")
            assert heartbeat.result(timeout=2)["status"] == "running"
            assert len(overview.result(timeout=2)["projects"]) == 2
        finally:
            resume.set()
        slow.result(timeout=2)


def test_real_low_volume_uses_default_protection(monkeypatch):
    """No managed_volume fixture here. Use real low capacity or inject 64 GiB."""
    import shutil
    from types import SimpleNamespace

    from hbdata import governance
    from hbdata.catalog import GiB

    lab = Path(__file__).resolve().parents[1] / ".lab"
    assert not lab.is_symlink()
    root = lab / f"low-space-{uuid4().hex}"
    assert shutil.disk_usage(lab.parent).free >= GiB
    root.mkdir(mode=0o700, parents=True)
    with closing(Engine(root / "test")) as db:
        assert db.config()["floor_bytes"] == 100 * GiB
        db.execute(db.admin_token, "projects.register", {"project_id": "p"})
        if shutil.disk_usage(root).free > 100 * GiB:
            volume = SimpleNamespace(total=500 * GiB, free=64 * GiB)
            monkeypatch.setattr(governance, "shutil", SimpleNamespace(disk_usage=lambda _: volume))
        assert db.disk()["available_bytes"] == 0
        with failure("disk_floor"):
            db.execute(
                db.admin_token,
                "runs.begin",
                {"project_id": "p", "request_id": "job", "reserve_bytes": 1},
            )
        assert not list((root / "test/runs").iterdir())
        assert db.scalar("SELECT COUNT(*) FROM intents") == 0


def test_cross_project_writes_reserve_physical_overhead(c, monkeypatch):
    from types import SimpleNamespace

    from hbdata import governance
    from hbdata.catalog import GiB

    entering = threading.Event()
    release = threading.Event()
    real = storage.ingest

    def hold(source, *args, **kwargs):
        if source == c.data("a"):
            entering.set()
            assert release.wait(6)
        return real(source, *args, **kwargs)

    fake = SimpleNamespace(total=200 * GiB, free=100 * GiB + 32768)
    monkeypatch.setattr(governance, "shutil", SimpleNamespace(disk_usage=lambda _: fake))
    monkeypatch.setattr(storage, "ingest", hold)
    with ThreadPoolExecutor(1) as pool:
        first = pool.submit(c.put, "a")
        assert entering.wait(3)
        try:
            assert c.admin("overview")["disk"]["reserved_bytes"] > 16384
            with failure("disk_floor"):
                c.put("b")
            assert c.db.scalar("SELECT COUNT(*) FROM intents WHERE project_id='b'") == 0
        finally:
            release.set()
        first.result(timeout=2)
    assert c.put("b")["charged_bytes"] == 100


def test_mixed_clones_charge_copied_and_changed_files(c, monkeypatch):
    import os

    (c.data("a") / "clone").write_bytes(b"x" * 40)
    version = c.put(public=True)["version_id"]

    def mixed(source, parent, name):
        if name != "clone":
            return False
        # Deterministic clone-success simulation even on non-APFS CI hosts.
        fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400, dir_fd=parent)
        try:
            assert os.write(fd, os.pread(source, 40, 0)) == 40
        finally:
            os.close(fd)
        return True

    monkeypatch.setattr(storage, "_clone", mixed)
    result = c.call("b", "assets.materialize", version_id=version, request_id="copy", writable=True)
    assert result["charged_bytes"] == 100
    path = Path(result["path"])
    (path / "new").write_bytes(b"n" * 90)
    assert c.call("b", "budget.status")["used_bytes"] == 190
    (path / "clone").write_bytes(b"q" * 60)
    assert c.call("b", "budget.status")["used_bytes"] == 250
    assert c.call("b", "assets.verify", version_id=version)["verified"]


def test_interrupted_copy_never_issues_receipt(c, monkeypatch):
    c.put()
    c.db.close()
    root = c.root / "source"
    before = storage.scan(root)
    original = storage._check

    def interrupt(fd, entry, *, output=None):
        original(fd, entry, output=output)
        if output is not None:
            raise OSError("simulated interrupted copy")

    monkeypatch.setattr(storage, "_check", interrupt)
    with pytest.raises(OSError, match="simulated"):
        backup.backup(root, c.root / "interrupted")
    assert not (c.root / "interrupted/receipt.json").exists()
    assert not (c.root / "interrupted/payload/.hbdata-v1").exists()
    assert storage.scan(root) == before
