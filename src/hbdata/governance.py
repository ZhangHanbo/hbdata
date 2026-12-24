"""Quota commitments, policy revisions and reversible catalog quarantine."""

from __future__ import annotations

import json
import secrets
import shutil
import time

from .catalog import MAX_BYTES, Catalog, check, encode, ident, own_dir, sha, uid, utc

DAY = 86400
DAY_FIELDS = {"temp_days", "cache_days", "intermediate_days", "quarantine_days"}
RULES = DAY_FIELDS | {"auto_quarantine"}
LIFETIMES = {"temp", "cache", "intermediate"}


def size(amount):
    check(type(amount) is int and 0 < amount <= MAX_BYTES, "额度须为正整数，单位为字节")
    return amount


class Governance(Catalog):
    def project(self, project_id):
        return self.one("SELECT * FROM projects WHERE project_id=?", ident(project_id))

    def inbox(self, project_id):
        path = self.root / "projects" / ident(project_id) / "inbox"
        check(
            not path.is_symlink() and path.is_dir() and path.resolve(strict=True) == path,
            "项目收件目录缺失或出现链接",
            "unsafe_path",
            409,
        )
        return path

    def register(self, project_id: str, name: str = "", limit_bytes: int | None = None):
        ident(project_id)
        check(
            project_id.casefold() != "public"
            and not self.scalar("SELECT 1 FROM projects WHERE project_id=? COLLATE NOCASE", project_id),
            "项目标识已占用",
            "conflict",
            409,
        )
        check(len(name) <= 128, "项目名过长")
        overrides = {} if limit_bytes is None else {"limit_bytes": size(limit_bytes)}
        folder = self.root / "projects" / project_id
        check(
            not folder.exists() and not folder.is_symlink(),
            "项目目录已存在，请核对归属",
            "conflict",
            409,
        )
        own_dir(folder)
        own_dir(folder / "inbox")
        token = secrets.token_urlsafe(32)
        self.sql(
            "INSERT INTO projects VALUES (?,?,?,?,?)",
            project_id,
            name or project_id,
            sha(token),
            encode(overrides),
            utc(),
        )
        return {**self.budget(project_id), "token": token}

    def rotate(self, project_id: str):
        self.project(project_id)
        token = secrets.token_urlsafe(32)
        self.sql("UPDATE projects SET credential=? WHERE project_id=?", sha(token), project_id)
        return {"project_id": project_id, "token": token}

    def effective(self, project_id: str = ""):
        cfg = self.config()
        if project_id:
            local = json.loads(self.project(project_id)["overrides"])
            cfg["limit_bytes"] = cfg["default_limit_bytes"]
            cfg.update(local)
            cfg["auto_quarantine"] = cfg["auto_quarantine"] and self.config()["auto_quarantine"]
        return cfg

    def preview(self, changes: dict, project_id: str = ""):
        before = self.effective(project_id)
        fields = RULES | (
            {"limit_bytes"}
            if project_id
            else {"floor_bytes", "default_limit_bytes", "public_limit_bytes"}
        )
        check(bool(changes) and changes.keys() <= fields, "字段不在允许的策略范围内")
        for field, value in changes.items():
            if field == "auto_quarantine":
                check(type(value) is bool, "自动隔离开关必须是布尔值")
                check(
                    not (project_id and value and not self.config()["auto_quarantine"]),
                    "全局模板尚未开放自动隔离",
                )
            elif field in DAY_FIELDS:
                check(type(value) is int and 1 <= value <= 36500, "期限须为 1 至 36500 个整天")
            else:
                size(value)
        key = uid("preview")
        expires = time.time() + 900
        self.sql(
            "INSERT INTO previews VALUES(?,?,?,?,?,0)",
            key,
            project_id,
            before["revision"],
            encode(changes),
            expires,
        )
        targets = (
            [project_id]
            if project_id
            else [p["project_id"] for p in self.rows("SELECT project_id FROM projects")]
        )
        return {
            "preview_id": key,
            "before": before,
            "after": {**before, **changes},
            "expires": expires,
            "project_id": project_id,
            "scope": targets,
            "includes_new_projects": not project_id,
        }

    def update_config(self, cfg):
        cfg["revision"] += 1
        self.sql("UPDATE config SET body=? WHERE id=1", encode(cfg))

    def confirm(self, preview_id: str):
        preview = self.one("SELECT * FROM previews WHERE id=?", preview_id)
        cfg = self.config()
        check(
            preview["revision"] == cfg["revision"]
            and not preview["applied"]
            and preview["expires"] > time.time(),
            "预览已失效，请重新核对",
            "stale_preview",
            409,
        )
        changes = json.loads(preview["changes"])
        project_id = preview["project_id"]
        if project_id:
            overrides = json.loads(self.project(project_id)["overrides"])
            self.sql(
                "UPDATE projects SET overrides=? WHERE project_id=?",
                encode({**overrides, **changes}),
                project_id,
            )
        else:
            cfg.update(changes)
        self.update_config(cfg)
        self.sql("UPDATE previews SET applied=1 WHERE id=?", preview_id)
        self.audit(
            "policy.revision", project_id, encode({"revision": cfg["revision"], "changes": changes})
        )
        return self.effective(project_id)

    def pause(self, paused: bool = True):
        cfg = self.config()
        cfg["paused"] = paused
        self.update_config(cfg)
        return cfg

    def sum_reserved(self, domain=None):
        where = "AND domain=?" if domain else ""
        pending = self.scalar(
            "SELECT COALESCE(SUM(reserved_bytes),0) FROM intents WHERE status IN ('pending','interrupted') "
            + where,
            *([domain] if domain else []),
        )
        return pending + self.scalar(
            "SELECT COALESCE(SUM(reserved_bytes),0) FROM runs "
            + ("WHERE project_id=?" if domain else ""),
            *([domain] if domain else []),
        )

    def disk(self):
        disk = shutil.disk_usage(self.root)
        floor = self.config()["floor_bytes"]
        reserved = self.sum_reserved()
        # Include file data, catalog/metadata overhead and temporary allocations
        # of other in-flight projects until the corresponding intent completes.
        for item in self.rows(
            "SELECT reserved_bytes, reply FROM intents WHERE status='pending' AND reply IS NOT NULL"
        ):
            peak = json.loads(item["reply"])["physical_bytes"]
            reserved += max(0, peak - item["reserved_bytes"])
        return {
            "free_bytes": disk.free,
            "total_bytes": disk.total,
            "floor_bytes": floor,
            "reserved_bytes": reserved,
            "available_bytes": max(0, disk.free - floor - reserved),
        }

    def budget(self, project_id: str):
        domain = project_id
        used = self.scalar("SELECT COALESCE(SUM(bytes),0) FROM objects WHERE domain=?", domain)
        preserved = self.scalar(
            "SELECT COALESCE(SUM(reserved_bytes),0) FROM intents WHERE domain=? AND status='preserved'",
            domain,
        )
        used += preserved
        held = self.sum_reserved(domain)
        result = {}
        if domain == "public":
            limit = self.config()["public_limit_bytes"]
        else:
            p = self.project(project_id)
            limit = self.effective(project_id)["limit_bytes"]
            used += self.scalar(
                "SELECT COALESCE(SUM(accounted_bytes),0) FROM runs WHERE project_id=?", project_id
            )
            used += self.scalar(
                "SELECT COALESCE(SUM(bytes),0) FROM views WHERE project_id=?", project_id
            )
            result.update(project_id=project_id, name=p["name"], inbox=str(self.inbox(project_id)))
        result.update(
            used_bytes=used,
            preserved_bytes=preserved,
            reserved_bytes=held,
            limit_bytes=limit,
            available_bytes=max(0, limit - used - held),
            level=(
                "limited"
                if used + held >= limit
                else "warning"
                if (used + held) * 5 >= limit * 4
                else "normal"
            ),
        )
        return result

    def admit(self, domain, amount, *, inflight=False, overhead=0, physical_bytes=None):
        # All domains reserve against one volume. Recheck under a short writer
        # transaction; the caller must persist its reservation before commit.
        self.begin_write()
        physical = (amount if physical_bytes is None else physical_bytes) + overhead
        quota = self.budget(domain)
        ceiling = quota["limit_bytes"] * (110 if inflight and domain != "public" else 100) // 100
        remaining = max(0, ceiling - quota["used_bytes"] - quota["reserved_bytes"])
        check(
            amount <= remaining,
            "项目或公共库额度不足",
            "quota",
            409,
            available_bytes=remaining,
            required_bytes=amount,
            shortfall_bytes=amount - remaining,
        )
        free = self.disk()["available_bytes"]
        check(
            physical <= free,
            "全机需保留安全余量",
            "disk_floor",
            409,
            available_bytes=free,
            required_bytes=physical,
            shortfall_bytes=physical - free,
        )
        return physical

    def private_asset(self, project_id, version_id):
        return self.one(
            "SELECT * FROM assets WHERE project_id=? AND version_id=? AND public=0",
            project_id,
            version_id,
        )

    def pin(self, project_id: str, version_id: str):
        obj = self.private_asset(project_id, version_id)
        check(obj["status"] == "active", "请先恢复隔离版本")
        self.sql("UPDATE assets SET pinned=1 WHERE version_id=?", version_id)
        return self.explain(project_id, version_id)

    def release(self, project_id: str, version_id: str):
        self.private_asset(project_id, version_id)
        self.sql("UPDATE assets SET pinned=0 WHERE version_id=?", version_id)
        return self.explain(project_id, version_id)

    def attest(self, project_id: str, version_id: str, proof: str):
        obj = self.private_asset(project_id, version_id)
        check(obj["kind"] in LIFETIMES and 1 <= len(proof.strip()) <= 512, "需要适用的可重建依据")
        self.sql("UPDATE assets SET proof=? WHERE version_id=?", proof, version_id)
        return self.explain(project_id, version_id)

    def explain(self, project_id: str, version_id: str):
        obj = self.private_asset(project_id, version_id)
        cfg = self.effective(project_id)
        life = cfg.get(obj["kind"] + "_days")
        deadline = obj["last_use"] + life * DAY if life else None
        reasons = []
        if cfg["paused"]:
            reasons.append("维护已暂停")
        if obj["status"] != "active":
            reasons.append("已隔离，仍占用额度")
        if obj["pinned"]:
            reasons.append("已固定")
        if obj["kind"] not in LIFETIMES:
            reasons.append("保护类别")
        elif not obj["proof"]:
            reasons.append("缺少管理员核验的重建依据")
        if deadline and time.time() < deadline:
            reasons.append("未到复核期")
        if self.scalar("SELECT 1 FROM views WHERE version_id=?", version_id):
            reasons.append("仍有独立工作副本")
        if any(
            version_id in json.loads(row["input_ids"])
            for row in self.rows("SELECT input_ids FROM runs WHERE project_id=?", project_id)
        ):
            reasons.append("运行记录依赖该版本")
        if self.scalar("SELECT 1 FROM stages WHERE version_id=?", version_id):
            reasons.append("已发布的任务产物")
        if self.scalar(
            "SELECT 1 FROM intents WHERE project_id=? AND status IN ('pending','interrupted')",
            project_id,
        ):
            reasons.append("有操作待核实")
        return {
            "version_id": version_id,
            "name": obj["name"],
            "eligible": not reasons,
            "reason": "、".join(reasons) if reasons else "符合隔离条件",
            "review_after": deadline,
            "revision": cfg["revision"],
            "status": obj["status"],
            "pinned": bool(obj["pinned"]),
        }

    def plan(self, project_id: str):
        self.project(project_id)
        rows = self.rows("SELECT version_id FROM assets WHERE project_id=? AND public=0", project_id)
        return {"items": [self.explain(project_id, row["version_id"]) for row in rows]}

    def quarantine(self, project_id: str, version_id: str):
        decision = self.explain(project_id, version_id)
        check(decision["eligible"], decision["reason"], "protected", 409)
        self.verify_stored(self.private_asset(project_id, version_id))
        return self._quarantine_verified(project_id, version_id)

    def _quarantine_verified(self, project_id, version_id):
        self.begin_write()
        decision = self.explain(project_id, version_id)
        check(decision["eligible"], decision["reason"], "protected", 409)
        self.sql(
            "UPDATE assets SET status='quarantined',quarantined_at=? WHERE version_id=?",
            utc(),
            version_id,
        )
        self.audit("quarantine.version", project_id, version_id)
        return self.explain(project_id, version_id)

    def restore(self, project_id: str, version_id: str):
        obj = self.private_asset(project_id, version_id)
        check(obj["status"] == "quarantined", "该版本未隔离", "conflict", 409)
        self.verify_stored(obj)
        self.sql(
            "UPDATE assets SET status='active',quarantined_at=NULL,last_use=?,proof=NULL WHERE version_id=?",
            time.time(),
            version_id,
        )
        self.audit("restore.version", project_id, version_id)
        return self.explain(project_id, version_id)

    def sweep(self, project_id: str):
        cfg = self.effective(project_id)
        check(not cfg["paused"] and cfg["auto_quarantine"], "未启用自动隔离", "protected", 409)
        targets = [r["version_id"] for r in self.plan(project_id)["items"] if r["eligible"]]
        for key in targets:
            self.verify_stored(self.private_asset(project_id, key))
        self.begin_write()
        cfg = self.effective(project_id)
        check(not cfg["paused"] and cfg["auto_quarantine"], "未启用自动隔离", "protected", 409)
        return {"items": [self._quarantine_verified(project_id, key) for key in targets]}

    def preserve(self, project_id: str, request_id: str):
        """Keep an unpublished operation invisible and charged. Never reuse its request ID."""
        item = self.one(
            "SELECT * FROM intents WHERE project_id=? AND request_id=?", project_id, ident(request_id)
        )
        if item["status"] == "preserved":
            return json.loads(item["reply"])
        check(item["status"] == "interrupted", "仅可封存经核对的中断请求", "conflict", 409)
        target = item["target"]
        if item["operation"] == "assets.materialize":
            from pathlib import Path

            location = Path(target)
            check(
                location.parent == self.root / "views", "副本位置不属于当前数据根", "unsafe_path", 409
            )
            target = ident(location.name)
        reply = {
            "request_id": request_id,
            "operation": item["operation"],
            "status": "preserved",
            "charged_bytes": item["reserved_bytes"],
        }
        self.sql(
            "UPDATE intents SET status='preserved',target=?,reply=? WHERE project_id=? AND request_id=?",
            target,
            encode(reply),
            project_id,
            request_id,
        )
        self.audit("maintenance.sealed", project_id, encode(reply))
        return reply

    def maintenance_status(self, project_id: str):
        self.project(project_id)
        return {
            "quarantined": self.rows(
                "SELECT version_id,name,bytes,quarantined_at FROM assets WHERE project_id=? AND status='quarantined'",
                project_id,
            ),
            "preserved": self.rows(
                "SELECT request_id,operation,reserved_bytes AS charged_bytes,created_at FROM intents WHERE project_id=? AND status='preserved'",
                project_id,
            ),
            "interrupted": self.rows(
                "SELECT request_id,operation,reserved_bytes,created_at FROM intents WHERE project_id=? AND status IN ('pending','interrupted')",
                project_id,
            ),
        }
