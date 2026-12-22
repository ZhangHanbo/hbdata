"""Shared service boundary. No method is reachable without an explicit registration."""

from __future__ import annotations

import json
import sqlite3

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
}
READS = {
    "audit.list",
    "policies.effective",
    "retention.explain",
    "maintenance.status",
    "maintenance.plan",
    "budget.status",
}


class Engine(Jobs):
    def __init__(self, root):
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
        projects = [
            self.budget(p["project_id"])
            for p in self.rows("SELECT project_id FROM projects" + where, *params)
        ]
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

    def execute(self, token: str, op: str, data: dict | None = None):
        data = {} if data is None else data
        with self.mutex:
            self.validate_layout()
            actor = self.authenticate(token)
            if op == "overview":
                return self.overview(actor)
            check(op in self.api, "未知接口", "not_found", 404)
            check(type(data) is dict, "请求体需为 JSON 对象")
            pid = data.get("project_id", "")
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
            if not isinstance(pid, str):
                raise Problem("invalid", "项目标识必须为字符串", 422)
            try:
                # Account for writes by native tools before approving more work.
                if (
                    op
                    in {
                        "runs.begin",
                        "runs.reserve_more",
                        "assets.import_tree",
                        "assets.materialize",
                        "outputs.commit",
                        "handoffs.receive",
                    }
                    and pid
                ):
                    self.measure_views(pid)
                self.db.execute("BEGIN IMMEDIATE")
                reply = self.api[op](**data)
                if op not in READS:
                    self.audit(op, pid)
                self.db.commit()
                return reply
            except BaseException as exc:
                self.db.rollback()
                self.sql("UPDATE intents SET status='interrupted' WHERE status='pending'")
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
                    raise exc from None
                raise
