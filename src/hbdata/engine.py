"""Shared service boundary. No method is reachable without an explicit registration."""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing, contextmanager

from pydantic import ConfigDict, ValidationError, validate_call

from .catalog import Problem, check
from .jobs import Jobs
from .storage import StorageError
from .versions import ASSET_INFO, summary

ENDPOINTS = {
    "projects.register": "register",
    "projects.token": "rotate",
    "policies.preview": "preview",
    "policies.effective": "effective",
    "policies.confirm": "confirm",
    "policies.pause": "pause",
    "assets.import_tree": "import_tree",
    "assets.resolve": "resolve",
    "assets.verify": "verify",
    "assets.materialize": "materialize",
    "runs.begin": "begin",
    "runs.heartbeat": "heartbeat",
    "runs.reserve_more": "reserve_more",
    "runs.finish": "finish",
    "runs.reconcile": "reconcile",
    "outputs.stage": "stage",
    "outputs.pending": "pending",
    "outputs.commit": "commit",
    "outputs.abort": "abort",
    "retention.pin": "pin",
    "retention.release": "release",
    "retention.explain": "explain",
    "retention.attest": "attest",
    "maintenance.plan": "plan",
    "maintenance.status": "maintenance_status",
    "maintenance.quarantine": "quarantine",
    "maintenance.restore": "restore",
    "maintenance.sweep": "sweep",
    "maintenance.preserve": "preserve",
    "handoffs.preserve": "preserve_handoff",
    "handoffs.prepare": "prepare",
    "handoffs.record": "record",
    "handoffs.receive": "receive",
    "budget.status": "measure_views",
    "audit.list": "audit_list",
}
ADMIN = {
    "projects.register",
    "projects.token",
    "policies.confirm",
    "policies.preview",
    "policies.pause",
    "runs.reconcile",
    "retention.attest",
    "maintenance.quarantine",
    "maintenance.restore",
    "maintenance.sweep",
    "maintenance.preserve",
    "handoffs.preserve",
}
READS = {
    "outputs.pending",
    "audit.list",
    "policies.effective",
    "retention.explain",
    "maintenance.status",
    "maintenance.plan",
    "budget.status",
}


WRITES_WITH_VIEWS = {
    "runs.begin",
    "runs.reserve_more",
    "assets.import_tree",
    "assets.materialize",
    "outputs.commit",
    "handoffs.receive",
}
# These calls first read frozen files or private project trees. Their SQLite
# write transactions start at admission or the first DML, never around hashing.
FILE_CALLS = WRITES_WITH_VIEWS | {
    "budget.status",
    "runs.heartbeat",
    "runs.finish",
    "runs.reconcile",
    "outputs.stage",
    "maintenance.restore",
    "maintenance.quarantine",
    "maintenance.sweep",
    "assets.verify",
}


class Engine(Jobs):
    def __init__(self, root):
        self._gate = threading.Condition()
        self._busy = set()
        self._active = 0
        self._closing = False
        self._io_slots = threading.BoundedSemaphore(4)
        super().__init__(root)
        self.api = {
            op: validate_call(getattr(self, method), config=ConfigDict(strict=True))
            for op, method in ENDPOINTS.items()
        }

    def audit_list(self, project_id: str = ""):
        return {
            "items": self.rows(
                "SELECT time,operation,project_id,message FROM audit "
                + ("WHERE project_id=? " if project_id else "")
                + "ORDER BY id DESC LIMIT 300",
                *([project_id] if project_id else []),
            )
        }

    def overview(self, actor):
        params = [actor] if actor else []
        where = " WHERE project_id=?" if actor else ""
        projects, errors = [], []
        for row in self.rows("SELECT project_id FROM projects" + where, *params):
            pid = row["project_id"]
            try:
                projects.append(self.budget(pid))
            except (Problem, OSError, ValueError, KeyError) as exc:
                # One unavailable inbox must not prevent diagnosis of its peers.
                code = exc.code if isinstance(exc, Problem) else "damaged_project"
                errors.append({"project_id": pid, "code": code})
        assets = [
            summary(row)
            for row in self.rows(
                f"SELECT {ASSET_INFO} FROM assets"
                + where
                + (" OR public=1" if actor else "")
                + " ORDER BY created_at DESC,rowid DESC",
                *params,
            )
        ]
        return {
            "role": "project" if actor else "admin",
            "projects": projects,
            "project_errors": errors,
            "disk": self.disk(),
            "public": self.budget("public"),
            "assets": assets,
            "runs": self.rows("SELECT * FROM runs" + where + " ORDER BY created_at DESC", *params),
            "handoffs": self.rows(
                "SELECT * FROM handoffs" + where + " ORDER BY created_at DESC", *params
            ),
            "audit": self.audit_list(actor or "")["items"],
            "policy": self.effective(actor or ""),
        }

    def close(self):
        # Keep the offline backup lock until every file writer has stopped.
        with self._gate:
            self._closing = True
            self._gate.notify_all()
            self._gate.wait_for(lambda: self._active == 0)
            super().close()

    @contextmanager
    def _access(self, op, pid, public):
        owners = {pid} if pid else set()
        if public:
            owners.add("public")
        if op == "projects.register":
            owners.add("")  # SQLite project names are case-insensitive for registration.
        with self._gate:
            ready = self._gate.wait_for(
                lambda: self._closing or self._busy.isdisjoint(owners), timeout=1.0
            )
            check(ready and not self._closing, "项目正在操作或服务正在关闭", "busy", 409)
            self._busy.update(owners)
            self._active += 1
        slot = False
        try:
            if op in FILE_CALLS:
                slot = self._io_slots.acquire(timeout=1.0)
                check(slot, "文件校验繁忙，请稍后重试", "busy", 409)
            self.validate_layout()
            uri = (self.root / "catalog.sqlite").as_uri() + "?mode=rw"
            with closing(sqlite3.connect(uri, uri=True, isolation_level="IMMEDIATE", timeout=3)) as db:
                db.row_factory = sqlite3.Row
                db.executescript(
                    "PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON; PRAGMA trusted_schema=OFF;"
                )
                self._request.connection = db
                yield
        finally:
            self._request.__dict__.clear()
            if slot:
                self._io_slots.release()
            with self._gate:
                self._busy.difference_update(owners)
                self._active -= 1
                self._gate.notify_all()

    def execute(self, token: str, op: str, data: dict | None = None):
        data = {} if data is None else data
        check(type(data) is dict, "请求体需为 JSON 对象")
        pid = data.get("project_id", "")
        check(isinstance(pid, str), "项目标识必须为字符串")
        public = op == "assets.import_tree" and data.get("public") is True
        try:
            with self._access(op, pid, public):
                actor = self.authenticate(token)
                if op == "overview":
                    return self.overview(actor)
                check(op in self.api, "未知接口", "not_found", 404)
                if actor:
                    if op in {"policies.effective", "audit.list"} and not pid:
                        pid = actor
                        data = {**data, "project_id": pid}
                    check(
                        op not in ADMIN and pid == actor and not data.get("public"),
                        "需要相应项目权限或管理员确认",
                        "forbidden",
                        403,
                    )
                return self._execute(op, pid, data)
        except (OSError, sqlite3.Error, json.JSONDecodeError) as exc:
            raise Problem("io_error", "文件或账本不可用，请检查磁盘与权限", 503) from exc

    def _execute(self, op, pid, data):
        try:
            if op in WRITES_WITH_VIEWS and pid:
                self.measure_views(pid)
                self.db.commit()  # Preserve the measurement even if admission fails.
            if op not in FILE_CALLS and op not in READS:
                self.begin_write()
            reply = self.api[op](**data)
            if op not in READS:
                self.audit(op, pid)
            self.db.commit()
            return reply
        except BaseException as exc:
            self.db.rollback()
            request = getattr(self._request, "intent", None)
            if request is not None:
                self.sql(
                    """UPDATE intents SET status='interrupted'
                    WHERE project_id=? AND request_id=? AND status='pending'""",
                    *request,
                )
                self.db.commit()
            if isinstance(exc, ValidationError):
                raise Problem(
                    "invalid",
                    "接口参数不符合规范",
                    422,
                    fields=[list(e["loc"]) for e in exc.errors()],
                ) from exc
            if isinstance(exc, StorageError):
                exc = Problem("storage", str(exc), 409)
            elif isinstance(exc, (OSError, sqlite3.Error, json.JSONDecodeError)):
                exc = Problem("io_error", "文件或账本不可用，请检查磁盘与权限", 503)
            if isinstance(exc, Problem):
                self.audit(op, pid, exc.code)
                self.db.commit()
                raise exc from None
            raise
