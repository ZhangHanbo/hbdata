"""Local runs and idempotent receipts from existing remote schedulers."""

from __future__ import annotations

import json
import re
import time

from . import storage
from .catalog import check, encode, ident, sha, uid, utc
from .governance import size
from .versions import KINDS, Versions, label, overhead

TERMINAL = {"succeeded", "failed", "cancelled"}
TRANSITIONS = {
    "prepared": {"submitted", "unknown", "failed"},
    "submitted": {"running", "unknown", "completed", "partial", "failed"},
    "running": {"unknown", "completed", "partial", "failed"},
    "unknown": {"running", "submitted", "completed", "partial", "failed"},
    "partial": {"completed", "partial", "unknown", "failed"},
    "completed": {"partial", "completed"},
}


class Jobs(Versions):
    def job(self, pid, rid, *, running=False):
        row = self.one("SELECT * FROM runs WHERE project_id=? AND run_id=?", pid, rid)
        check(not running or row["status"] == "running", "任务当前不可写", "not_running", 409)
        return row

    def begin(
        self,
        project_id: str,
        request_id: str,
        reserve_bytes: int,
        inputs: list[str] | None = None,
        risk: str = "normal",
    ):
        self.project(project_id)
        size(reserve_bytes)
        check(
            risk == "normal",
            "高风险任务需要经实测的硬隔离运行器，当前未开放",
            "isolation_unavailable",
            409,
        )
        inputs = inputs or []
        check(len(inputs) <= 128 and len(inputs) == len(set(inputs)), "输入重复或超出单次上限")
        op = "runs.begin"
        fingerprint = sha(encode([reserve_bytes, inputs, risk]))
        prev = self.previous(project_id, request_id, op, fingerprint)
        if prev:
            state = self.job(project_id, prev["run_id"])["status"]
            check(
                state == "running",
                "任务已结束或需要核实，禁止重用旧的可写路径",
                "not_running",
                409,
                run_id=prev["run_id"],
                run_status=state,
            )
            return prev
        objects = [self.lookup(project_id, key) for key in inputs]
        manifests = [self.check_manifest(obj) for obj in objects]
        fallback = sum(obj["bytes"] for obj in objects)
        allow = (
            reserve_bytes + fallback <= self.budget(project_id)["available_bytes"]
            and self.disk()["available_bytes"]
            >= reserve_bytes + fallback + sum(map(overhead, manifests)) + 16384
        )
        amount = reserve_bytes + (fallback if allow else 0)
        peak = self.admit(project_id, amount, overhead=sum(map(overhead, manifests)) + 16384)
        rid = uid("run")
        path = self.root / "runs" / rid
        self.intent(project_id, request_id, op, fingerprint, project_id, amount, rid, physical=peak)
        path.mkdir(mode=0o700)
        for name in ("inputs", "output", "work"):
            (path / name).mkdir(mode=0o700)
        paths = {}
        copied = 0
        for obj, manifest in zip(objects, manifests):
            key = obj["version_id"]
            target = path / "inputs" / key
            copied += storage.materialize(self.store_path(obj), manifest, target, allow_fallback=allow)
            paths[key] = str(target)
        self.db.execute("BEGIN IMMEDIATE")
        for obj in objects:
            self.touch(obj)
        self.sql(
            "INSERT INTO runs VALUES(?,?,'running',?,?,?,?,?,?)",
            rid,
            project_id,
            risk,
            reserve_bytes,
            copied,
            utc(),
            time.time(),
            encode(inputs),
        )
        return self.complete(
            project_id,
            request_id,
            {
                "run_id": rid,
                "status": "running",
                "path": str(path),
                "work": str(path / "work"),
                "output": str(path / "output"),
                "inputs": paths,
                "reserved_bytes": reserve_bytes,
            },
        )

    def measure_job(self, row):
        folder = self.root / "runs" / row["run_id"]
        produced = sum(storage.scan(folder / n)["bytes"] for n in ("work", "output"))
        original = row["accounted_bytes"]
        previous = self.scalar(
            "SELECT COALESCE(SUM(bytes),0) FROM run_usage WHERE run_id=?", row["run_id"]
        )
        delta = produced - previous
        delta = max(0, delta)
        # Monotonic until a verified final reconciliation. Never credit unknown releases.
        self.sql("INSERT OR REPLACE INTO run_usage VALUES(?,?)", row["run_id"], previous + delta)
        self.sql(
            "UPDATE runs SET accounted_bytes=?, reserved_bytes=max(0,reserved_bytes-?),heartbeat=? WHERE run_id=?",
            original + delta,
            delta,
            time.time(),
            row["run_id"],
        )
        return self.job(row["project_id"], row["run_id"])

    def heartbeat(self, project_id: str, run_id: str):
        row = self.job(project_id, run_id, running=True)
        return self.measure_job(row)

    def reserve_more(self, project_id: str, run_id: str, additional_bytes: int):
        row = self.job(project_id, run_id, running=True)
        size(additional_bytes)
        self.admit(project_id, additional_bytes, inflight=True)
        self.sql(
            "UPDATE runs SET reserved_bytes=reserved_bytes+? WHERE run_id=?", additional_bytes, run_id
        )
        return {"run_id": run_id, "reserved_bytes": row["reserved_bytes"] + additional_bytes}

    def end(self, pid, rid, status, *, reconcile):
        check(status in TERMINAL | {"unknown"}, "不支持的终态")
        row = self.job(pid, rid)
        if status == row["status"]:
            return row
        check(
            row["status"] == "running" or (reconcile and row["status"] == "unknown"),
            "需核对原任务状态",
            "conflict",
            409,
        )
        if status != "unknown":
            check(
                not self.scalar("SELECT 1 FROM stages WHERE run_id=? AND status='pending'", rid),
                "有尚未提交或取消的输出",
                "protected",
                409,
            )
            check(
                not self.scalar(
                    "SELECT 1 FROM handoffs WHERE run_id=? AND status NOT IN ('received','failed','preserved')",
                    rid,
                ),
                "远程交接尚未完成",
                "protected",
                409,
            )
            if status == "succeeded":
                check(
                    not self.scalar(
                        "SELECT 1 FROM handoffs WHERE run_id=? AND status='preserved'", rid
                    ),
                    "未核实的回传不能标为成功",
                    "protected",
                    409,
                )
            self.measure_job(row)
            self.sql("UPDATE runs SET reserved_bytes=0 WHERE run_id=?", rid)
        self.sql("UPDATE runs SET status=? WHERE run_id=?", status, rid)
        return self.job(pid, rid)

    def finish(self, project_id: str, run_id: str, status: str = "succeeded"):
        return self.end(project_id, run_id, status, reconcile=False)

    def reconcile(self, project_id: str, run_id: str, status: str):
        if status == "running":
            row = self.job(project_id, run_id)
            check(row["status"] == "unknown", "仅失联任务可恢复运行", "conflict", 409)
            self.measure_job(row)
            self.sql("UPDATE runs SET status='running' WHERE run_id=?", run_id)
            return self.job(project_id, run_id)
        return self.end(project_id, run_id, status, reconcile=True)

    def pending(self, project_id: str, run_id: str):
        self.job(project_id, run_id)
        return {
            "items": self.rows(
                "SELECT * FROM stages WHERE project_id=? AND run_id=? AND status='pending' ORDER BY rowid",
                project_id,
                run_id,
            )
        }

    def stage(
        self,
        project_id: str,
        run_id: str,
        name: str,
        kind: str = "result",
        request_id: str | None = None,
    ):
        check(kind in KINDS, "不支持的数据类别")
        label(name)
        op = "outputs.stage"
        fp = sha(encode([run_id, name, kind]))
        if request_id is not None:
            prior = self.previous(project_id, request_id, op, fp)
            if prior:
                return prior
        self.job(project_id, run_id, running=True)
        tree = storage.scan(self.root / "runs" / run_id / "output")
        # Legacy callers have no request key. A second identical pending
        # manifest represents the same frozen output, never another obligation.
        self.begin_write()
        stage_id = self.scalar(
            """SELECT stage_id FROM stages WHERE project_id=? AND run_id=?
              AND name=? AND kind=? AND digest=? AND status='pending' ORDER BY rowid LIMIT 1""",
            project_id,
            run_id,
            name,
            kind,
            tree["digest"],
        )
        if not stage_id:
            stage_id = uid("stage")
            self.sql(
                "INSERT INTO stages VALUES(?,?,?,?,?,?,'pending',NULL)",
                stage_id,
                project_id,
                run_id,
                name,
                kind,
                tree["digest"],
            )
        receipt = {"stage_id": stage_id, "digest": tree["digest"], "bytes": tree["bytes"]}
        if request_id is not None:
            self.sql(
                "INSERT INTO intents VALUES(?,?,?,?,'committed',?,0,?,?,?)",
                project_id,
                request_id,
                op,
                fp,
                project_id,
                stage_id,
                encode(receipt),
                utc(),
            )
        return receipt

    def commit(self, project_id: str, stage_id: str, request_id: str):
        row = self.one("SELECT * FROM stages WHERE project_id=? AND stage_id=?", project_id, stage_id)
        op = "outputs.commit"
        if row["status"] == "published":
            fp = sha(encode([row["digest"], row["name"], row["kind"], False, stage_id]))
            prev = self.previous(project_id, request_id, op, fp)
            check(prev, "该批次已经发布", "conflict", 409)
            return prev
        check(row["status"] == "pending", "本批次已取消", "conflict", 409)
        self.job(project_id, row["run_id"], running=True)
        source = self.root / "runs" / row["run_id"] / "output"
        manifest = storage.scan(source)
        check(manifest["digest"] == row["digest"], "输出在暂存后发生变化", "conflict", 409)
        result = self.publish(
            project_id,
            request_id,
            source,
            manifest,
            row["name"],
            row["kind"],
            False,
            op,
            stage_id,
            run_id=row["run_id"],
        )
        self.sql(
            "UPDATE stages SET status='published',version_id=? WHERE stage_id=?",
            result["version_id"],
            stage_id,
        )
        return result

    def abort(self, project_id: str, stage_id: str):
        row = self.one("SELECT * FROM stages WHERE project_id=? AND stage_id=?", project_id, stage_id)
        check(row["status"] != "published", "已发布的版本不可取消", "conflict", 409)
        self.sql("UPDATE stages SET status='aborted' WHERE stage_id=?", stage_id)
        return {"stage_id": stage_id, "status": "aborted"}

    def handoff(self, pid, hid):
        return self.one("SELECT * FROM handoffs WHERE project_id=? AND handoff_id=?", pid, hid)

    def prepare(self, project_id: str, run_id: str, backend: str, target: str, attempt_id: str):
        row = self.job(project_id, run_id, running=True)
        ident(target)
        ident(attempt_id)
        check(backend in ("ssh", "inspire"), "仅支持 SSH 和 Inspire 回执")
        existing = self.one(
            "SELECT * FROM handoffs WHERE project_id=? AND backend=? AND target=? AND attempt_id=?",
            project_id,
            backend,
            target,
            attempt_id,
            required=False,
        )
        if existing:
            check(existing["run_id"] == run_id, "远程尝试已关联另一任务", "conflict", 409)
            hid = existing["handoff_id"]
        else:
            hid = uid("handoff")
            self.sql(
                "INSERT INTO handoffs VALUES(?,?,?,?,?,?,'prepared','',?,NULL)",
                hid,
                project_id,
                run_id,
                backend,
                target,
                attempt_id,
                utc(),
            )
        return {**self.handoff(project_id, hid), "inputs": json.loads(row["input_ids"])}

    def preserve_handoff(self, project_id: str, handoff_id: str, reason: str):
        """Seal a lost delivery without changing the original receipt."""
        check(0 < len(reason.strip()) <= 512, "请说明核实依据")
        row = self.handoff(project_id, handoff_id)
        if row["status"] == "preserved":
            return row
        check(row["status"] in TRANSITIONS, "交接已结算", "conflict", 409)
        self.sql("UPDATE handoffs SET status='preserved' WHERE handoff_id=?", handoff_id)
        self.audit(
            "handoffs.sealed",
            project_id,
            encode({"handoff_id": handoff_id, "reason": reason, "prior": row["status"]}),
        )
        return self.handoff(project_id, handoff_id)

    def record(self, project_id: str, handoff_id: str, status: str, receipt: str = ""):
        obj = self.handoff(project_id, handoff_id)
        check(len(receipt) <= 512, "回执长度超限")
        prior = obj["status"]
        if prior == status and (not receipt or obj["receipt"] == receipt):
            return obj
        check(status in TRANSITIONS.get(prior, set()), "交接状态转换无效", "conflict", 409)
        if prior == "partial" and obj["receipt"]:
            check(status in {"partial", "completed"}, "已有完整摘要，请继续核对原回传", "conflict", 409)
        if status in ("completed", "partial"):
            prior_digest = obj["receipt"].removeprefix("sha256:")
            if not receipt and re.fullmatch("[a-f0-9]{64}", prior_digest):
                receipt = prior_digest
            if status == "completed" or receipt:
                check(
                    re.fullmatch("[a-f0-9]{64}", receipt.removeprefix("sha256:")),
                    "请提供完整的回传清单摘要",
                )
            if prior in ("partial", "completed") and prior_digest:
                check(
                    prior_digest == receipt.removeprefix("sha256:"),
                    "原回执与本次摘要不一致",
                    "conflict",
                    409,
                )
        self.sql(
            "UPDATE handoffs SET status=?,receipt=? WHERE handoff_id=?", status, receipt, handoff_id
        )
        return self.handoff(project_id, handoff_id)

    def receive(self, project_id: str, handoff_id: str, source: str, name: str, request_id: str):
        obj = self.handoff(project_id, handoff_id)
        check(
            obj["status"] in ("completed", "partial", "received"), "远程结果尚未确认", "protected", 409
        )
        path = self.source(project_id, source)
        manifest = storage.scan(path)
        check(
            obj["receipt"].removeprefix("sha256:") == manifest["digest"],
            "回传不完整或摘要冲突，保留原始材料",
            "integrity",
            409,
        )
        if obj["status"] == "received":
            existing = self.resolve(project_id, obj["version_id"])
            check(existing["name"] == name, "同一尝试不能覆盖结果", "conflict", 409)
            fingerprint = sha(encode([manifest["digest"], name, "result", False, handoff_id]))
            prior = self.previous(project_id, request_id, "handoffs.receive", fingerprint)
            if prior:
                return prior
            self.sql(
                "INSERT INTO intents VALUES(?,?,?,?,'committed',?,0,?,?,?)",
                project_id,
                ident(request_id),
                "handoffs.receive",
                fingerprint,
                project_id,
                obj["version_id"],
                encode(existing),
                utc(),
            )
            return existing
        result = self.publish(
            project_id,
            request_id,
            path,
            manifest,
            name,
            "result",
            False,
            "handoffs.receive",
            handoff_id,
            run_id=obj["run_id"],
        )
        self.sql(
            "UPDATE handoffs SET status='received',version_id=? WHERE handoff_id=?",
            result["version_id"],
            handoff_id,
        )
        return result
