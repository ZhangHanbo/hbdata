"""Cross-cutting tests using only new, synthetic data retained under .lab/."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from hbdata import storage
from hbdata.catalog import Problem
from hbdata.engine import Engine
from hbdata.server import create_app


def new_root():
    lab = Path(__file__).resolve().parents[1] / ".lab"
    lab.mkdir(exist_ok=True)
    return lab / uuid4().hex


class Demo:
    def __init__(self, managed_volume):
        self.workspace = new_root()
        managed_volume(self.workspace)
        self.workspace.mkdir(mode=0o700)
        self.path = self.workspace / "source"
        self.engine = Engine(self.path)
        self.p = self.admin("projects.register", project_id="a")
        self.token = self.p["token"]
        self.sample = Path(self.p["inbox"]) / "sample"
        self.sample.mkdir()
        (self.sample / "hello").write_text("hello")

    def admin(self, operation, **payload):
        return self.engine.execute(self.engine.admin_token, operation, payload)

    def call(self, operation, **payload):
        return self.engine.execute(self.token, operation, {"project_id": "a", **payload})

    def put(self, request_id="import", kind="dataset"):
        return self.call(
            "assets.import_tree", name="first", source="sample", kind=kind, request_id=request_id
        )

    def run(self, request_id="run", reserve_bytes=100, **args):
        return self.call("runs.begin", request_id=request_id, reserve_bytes=reserve_bytes, **args)

    def policy(self, changes, project_id=""):
        p = self.admin("policies.preview", changes=changes, project_id=project_id)
        return self.admin("policies.confirm", preview_id=p["preview_id"])


@pytest.fixture
def d(managed_volume):
    fixture = Demo(managed_volume)
    try:
        yield fixture
    finally:
        fixture.engine.close()


def failure(code):
    return pytest.raises(Problem, check=lambda e: e.code == code)


def test_service_never_adopts_user_files(d):
    path = new_root()
    path.mkdir()
    (path / "existing").write_text("preserve")
    with failure("unsafe_root"):
        Engine(path)
    assert [p.name for p in path.iterdir()] == ["existing"]
    with failure("busy"):
        Engine(d.path)
    with failure("unsafe_path"):
        d.call("assets.import_tree", name="a", request_id="rogue", source="../")
    with failure("unsafe_path"):
        d.call("assets.import_tree", name="a", request_id="rogue", source=str(path))
    assert not list((d.path / "manifests").iterdir())


def test_boundaries(d):
    obj = d.put()
    other = d.admin("projects.register", project_id="b")
    with failure("forbidden"):
        d.call("policies.confirm", preview_id="other")
    with failure("forbidden"):
        d.call("budget.status", project_id="b")
    with failure("forbidden"):
        d.call("assets.import_tree", public=True)
    with failure("not_found"):
        d.engine.execute(
            other["token"], "assets.resolve", {"project_id": "b", "version_id": obj["version_id"]}
        )
    mine = d.engine.execute(other["token"], "overview")
    assert not mine["assets"] and len(mine["projects"]) == 1
    d.admin("projects.token", project_id="a")
    with failure("unauthorized"):
        d.call("audit.list")
    assert other["token"] not in json.dumps(d.admin("overview"))


def test_dedup_and_conflicting_retries(d):
    obj = d.put()
    assert d.put() == obj and d.put("second")["charged_bytes"] == 0
    assert d.call("budget.status")["used_bytes"] == 5
    (d.sample / "hello").write_text("other")
    with failure("conflict"):
        d.put()
    assert d.call("assets.verify", version_id=obj["version_id"])["verified"]
    assert len(d.admin("overview")["assets"]) == 2


def test_public_account_and_private_modification(d):
    other = d.admin("projects.register", project_id="b")
    d.policy({"public_limit_bytes": 5})
    public = {"name": "shared", "source": "sample", "public": True, "request_id": "reusable"}
    first = d.admin("assets.import_tree", project_id="a", **public)
    src = Path(other["inbox"]) / "sample"
    src.mkdir()
    (src / "x").write_text("hello")
    assert not d.admin("assets.import_tree", project_id="b", **public)["charged_bytes"]
    assert d.admin("overview")["public"]["used_bytes"] == 5
    view = d.call(
        "assets.materialize", version_id=first["version_id"], request_id="clone", writable=True
    )
    (Path(view["path"]) / "hello").write_text("changed!")
    assert d.call("budget.status")["used_bytes"] == 8
    assert d.call("assets.verify", version_id=first["version_id"])["verified"]
    assert d.admin("budget.status", project_id="b")["used_bytes"] == 0
    (src / "x").write_text("different")
    with failure("quota"):
        d.admin("assets.import_tree", project_id="b", **{**public, "request_id": "other"})


def test_parallel_reservations_and_thresholds(d):
    d.policy({"limit_bytes": 100}, "a")

    def attempt(key):
        try:
            return d.run(key, 80)
        except Problem as exc:
            return exc.code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(attempt, ["r1", "r2"]))
    assert results.count("quota") == 1
    run = next(x for x in results if isinstance(x, dict))
    rid = run["run_id"]
    assert d.call("budget.status")["level"] == "warning"
    assert d.call("runs.reserve_more", run_id=rid, additional_bytes=30)["reserved_bytes"] == 110
    with failure("quota"):
        d.call("runs.reserve_more", run_id=rid, additional_bytes=1)
    assert d.call("budget.status")["level"] == "limited"
    (Path(run["work"]) / "a").write_bytes(b"x" * 20)
    assert d.call("runs.heartbeat", run_id=rid)["reserved_bytes"] == 90
    assert d.call("budget.status")["used_bytes"] == 20
    d.call("runs.finish", run_id=rid)
    assert d.call("budget.status")["available_bytes"] == 80


def test_disk_guard_and_high_risk(d):
    with failure("isolation_unavailable"):
        d.run(risk="high")
    d.policy({"floor_bytes": 2**52})
    with failure("disk_floor"):
        d.run()
    assert not d.admin("overview")["runs"]


def test_reboot_keeps_protection_and_reservations(d):
    run = d.run()
    d.engine.close()
    d.engine = Engine(d.path)
    assert d.admin("overview")["runs"][0]["status"] == "unknown"
    assert d.call("budget.status")["reserved_bytes"] == 100
    with failure("conflict"):
        d.call("runs.finish", run_id=run["run_id"])
    d.admin("runs.reconcile", project_id="a", run_id=run["run_id"], status="running")
    assert d.run() == run
    d.call("runs.finish", run_id=run["run_id"])
    assert d.call("budget.status")["reserved_bytes"] == 0


def test_outputs_are_frozen(d):
    run = d.run()
    out = Path(run["output"]) / "out.txt"
    out.write_text("1")

    def stage():
        return d.call("outputs.stage", run_id=run["run_id"], name="measurements")["stage_id"]

    bad = stage()
    out.write_text("2")
    with failure("conflict"):
        d.call("outputs.commit", stage_id=bad, request_id="publish")
    d.call("outputs.abort", stage_id=bad)
    good = stage()
    obj = d.call("outputs.commit", stage_id=good, request_id="publish")
    d.call("runs.finish", run_id=run["run_id"])
    assert d.call("outputs.commit", stage_id=good, request_id="publish") == obj
    assert d.call("assets.verify", version_id=obj["version_id"])["verified"]
    assert len(d.admin("overview")["assets"]) == 1


@pytest.mark.parametrize("step", ["ingest", "manifest", "complete"])
def test_failure_during_publication_keeps_prior_version(d, monkeypatch, step):
    old = d.put()
    (d.sample / "hello").write_text("different")

    def crash(*args):
        raise OSError("injected")

    if step == "ingest":
        monkeypatch.setattr(storage, "ingest", crash)
    if step == "manifest":
        monkeypatch.setattr(d.engine, "atomic_manifest", crash)
    if step == "complete":
        monkeypatch.setattr(d.engine, "complete", crash)
    with failure("io_error"):
        d.put("again")
    d.engine.close()
    d.engine = Engine(d.path)
    assert d.admin("overview")["assets"][0]["version_id"] == old["version_id"]
    assert len(d.admin("overview")["assets"]) == 1
    assert d.call("assets.verify", version_id=old["version_id"])["verified"]
    assert d.call("maintenance.status")["interrupted"][0]["request_id"] == "again"
    assert d.call("budget.status")["reserved_bytes"] == 9
    with failure("interrupted"):
        d.put("again")


def test_revoke_stale_previews_and_inherit(d):
    p = d.admin("policies.preview", changes={"cache_days": 14})
    d.admin("policies.pause", paused=True)
    with failure("stale_preview"):
        d.admin("policies.confirm", preview_id=p["preview_id"])
    with failure("invalid"):
        d.policy({"unknown_key": False})
    with failure("invalid"):
        d.policy({"temp_days": 0})
    d.policy({"cache_days": 15})
    d.admin("projects.register", project_id="child")
    assert d.admin("policies.effective", project_id="child")["cache_days"] == 15
    d.policy({"cache_days": 50}, "a")
    assert d.call("policies.effective")["cache_days"] == 50


def test_no_expiry_only_actions_and_restoration(d):
    version = d.put(kind="cache")["version_id"]
    d.engine.sql("UPDATE assets SET last_use=0")
    assert not d.call("maintenance.plan")["items"][0]["eligible"]
    d.admin("retention.attest", project_id="a", version_id=version, proof="verified recipe v1")
    with failure("protected"):
        d.admin("maintenance.sweep", project_id="a")
    d.policy({"auto_quarantine": True})
    d.call("retention.pin", version_id=version)
    assert not d.admin("maintenance.sweep", project_id="a")["items"]
    d.call("retention.release", version_id=version)
    d.admin("policies.pause", paused=True)
    with failure("protected"):
        d.admin("maintenance.sweep", project_id="a")
    d.admin("policies.pause", paused=False)
    assert d.admin("maintenance.sweep", project_id="a")["items"][0]["status"] == "quarantined"
    assert d.call("budget.status")["used_bytes"] == 5
    with failure("not_found"):
        d.call("assets.resolve", version_id=version)
    d.admin("maintenance.restore", project_id="a", version_id=version)
    assert d.call("assets.verify", version_id=version)["verified"]
    assert not d.call("maintenance.plan")["items"][0]["eligible"]


@pytest.mark.parametrize("backend", ["ssh", "inspire"])
def test_remote_result_is_idempotent(d, backend):
    run = d.run()
    args = {"run_id": run["run_id"], "backend": backend, "target": "lab", "attempt_id": "one"}
    h = d.call("handoffs.prepare", **args)
    assert h == d.call("handoffs.prepare", **args)
    hid = h["handoff_id"]
    digest = storage.scan(d.sample)["digest"]

    def record(status, receipt=""):
        return d.call("handoffs.record", handoff_id=hid, status=status, receipt=receipt)

    def receive(key):
        return d.call("handoffs.receive", handoff_id=hid, source="sample", name="run", request_id=key)

    record("submitted")
    record("unknown")
    with failure("protected"):
        d.call("runs.finish", run_id=run["run_id"])
    record("partial", digest)
    with failure("conflict"):
        record("completed", "f" * 64)
    (d.sample / "hello").write_text("part")
    with failure("integrity"):
        receive("receipt")
    (d.sample / "hello").write_text("hello")
    record("completed", digest)
    version = receive("receipt")["version_id"]
    assert receive("retry")["version_id"] == version and len(d.admin("overview")["assets"]) == 1
    d.call("runs.finish", run_id=run["run_id"])


def test_api_boundaries(d):
    with TestClient(create_app(d.engine), base_url="http://127.0.0.1:8765") as web:
        endpoint = "/api/v1/overview"
        assert web.get(endpoint).status_code == 401
        web.headers.update({"Authorization": "Bearer " + d.engine.admin_token})
        assert web.get(endpoint).json()["role"] == "admin"
        assert web.get(endpoint, headers={"Host": "other"}).status_code == 403
        assert web.get(endpoint, headers={"Origin": "https://other"}).status_code == 403
        assert web.post("/api/v1/projects.register", json={}).status_code == 403
        web.headers.update({"X-HBData-Request": "1"})
        assert (
            web.post(
                "/api/v1/projects.register", json={"project_id": "a", "limit_bytes": "2"}
            ).status_code
            == 422
        )
        assert web.post("/api/v1/no.unknown", json={}).status_code == 404
        assert web.post("/api/v1/projects.register", json={"project_id": "c"}).status_code == 200


def test_preserve_interrupted_and_backup(d, monkeypatch):
    from hbdata.backup import backup, restore

    def crash(*args):
        raise OSError("synthetic")

    with monkeypatch.context() as m:
        m.setattr(d.engine, "complete", crash)
        with failure("io_error"):
            d.put("retry")
    with failure("forbidden"):
        d.call("maintenance.preserve", request_id="retry")
    decision = d.admin("maintenance.preserve", project_id="a", request_id="retry")
    assert decision["status"] == "preserved"
    assert d.call("budget.status")["preserved_bytes"] == 5
    assert not d.admin("overview")["assets"]
    with failure("interrupted"):
        d.put("retry")
    d.engine.close()
    snap = d.workspace / "snap"
    receipt = backup(d.path, snap)
    dest = d.workspace / "restored"
    restore(snap, dest, receipt["sha256"])
    d.engine = Engine(dest)
    assert d.call("budget.status")["used_bytes"] == 5
    assert not d.admin("overview")["assets"]


def test_user_view_growth_precedes_new_quota(d):
    obj = d.put()
    view = d.call("assets.materialize", version_id=obj["version_id"], request_id="view", writable=True)
    d.policy({"limit_bytes": 256}, "a")
    (Path(view["path"]) / "hello").write_bytes(b"x" * 255)
    with failure("quota"):
        d.run("next", reserve_bytes=1)
    assert d.admin("overview")["projects"][0]["level"] == "limited"


def test_job_replay_after_termination_is_blocked(d):
    rid = d.run()["run_id"]
    d.call("runs.finish", run_id=rid)
    with failure("not_running") as detail:
        d.run()
    assert detail.value.details == {"run_id": rid, "run_status": "succeeded"}


def test_commit_reuses_unspent_reservation(d):
    d.policy({"limit_bytes": 100}, "a")
    run = d.run(reserve_bytes=100)
    (Path(run["output"]) / "scores").write_bytes(b"x" * 20)
    stage = d.call("outputs.stage", run_id=run["run_id"], name="scores")
    d.call("outputs.commit", stage_id=stage["stage_id"], request_id="publish")
    before = d.call("budget.status")
    assert (before["used_bytes"], before["reserved_bytes"]) == (40, 60)
    d.call("runs.finish", run_id=run["run_id"])
    assert d.call("budget.status")["used_bytes"] == 40


def test_damaged_root_is_not_reinitialized(d):
    d.engine.close()
    catalog = d.path / "catalog.sqlite"
    saved = d.path / "catalog.hold"
    catalog.rename(saved)
    with failure("damaged_root"):
        Engine(d.path)
    assert not catalog.exists()
    saved.rename(catalog)
    d.engine = Engine(d.path)
    assert len(d.admin("overview")["projects"]) == 1
