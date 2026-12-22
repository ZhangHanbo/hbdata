"""Immutable manifests, scoped storage and independent work trees."""

from __future__ import annotations

import json
import time
from pathlib import Path

from . import storage
from .catalog import check, encode, sha, uid, utc
from .governance import LIFETIMES, Governance

KINDS = LIFETIMES | {"dataset", "raw", "model", "result", "evidence"}
ASSET_INFO = "version_id,project_id,name,kind,public,bytes,digest,status,created_at,pinned,origin"


def label(name):
    check(name.strip() and len(name) <= 200 and not any(ord(c) < 32 for c in name), "请输入有效名称")
    return name


def summary(asset):
    info = {k: asset[k] for k in ASSET_INFO.split(",")}
    info.update(public=bool(asset["public"]), pinned=bool(asset["pinned"]))
    return info


def overhead(manifest):
    return (
        16384
        + 4096 * (len(manifest["directories"]) + len(manifest["files"]))
        + len(encode(manifest).encode()) * 3
    )


class Versions(Governance):
    def source(self, project_id, source):
        self.project(project_id)
        inbox = self.inbox(project_id)
        path = inbox / Path(source)
        check(
            path.is_relative_to(inbox)
            and path != inbox
            and ".." not in path.parts
            and "\x00" not in source,
            "仅可导入本项目收件目录下的独立目录",
            "unsafe_path",
            403,
        )
        return path

    def store_path(self, obj):
        return self.root / "objects" / ("public" if obj["public"] else obj["project_id"]) / "sha256"

    def lookup(self, project_id, version_id):
        self.project(project_id)
        asset = self.one(
            """SELECT * FROM assets WHERE version_id=? AND
                     (project_id=? OR public=1) AND status='active'""",
            version_id,
            project_id,
        )
        return asset

    def check_manifest(self, obj):
        manifest = json.loads(obj["manifest"])
        path = self.root / "manifests" / obj["version_id"]
        check(
            manifest["digest"] == obj["digest"]
            and not path.is_symlink()
            and path.is_file()
            and path.read_text(encoding="utf-8") == obj["manifest"],
            "独立清单与账本不一致",
            "integrity",
            409,
        )
        return manifest

    def verify_stored(self, obj):
        storage.verify(self.store_path(obj), self.check_manifest(obj))

    def touch(self, obj):
        self.sql("UPDATE assets SET last_use=? WHERE version_id=?", time.time(), obj["version_id"])

    def resolve(self, project_id: str, version_id: str):
        obj = self.lookup(project_id, version_id)
        self.touch(obj)
        return summary(obj)

    def verify(self, project_id: str, version_id: str):
        obj = self.lookup(project_id, version_id)
        self.verify_stored(obj)
        return {**summary(obj), "verified": True}

    def publish(
        self,
        project_id,
        request_id,
        source,
        manifest,
        name,
        kind,
        public,
        operation,
        origin,
        *,
        run_id=None,
    ):
        label(name)
        check(kind in KINDS, "不支持的数据类别")
        check(not public or kind in ("model", "dataset"), "公共库只接受明确批准的数据集和模型")
        domain = "public" if public else project_id
        fingerprint = sha(encode([manifest["digest"], name, kind, public, origin]))
        previous = self.previous(project_id, request_id, operation, fingerprint)
        if previous:
            return previous
        objects = {entry["sha256"]: entry["size"] for entry in manifest["files"]}
        new = [
            (domain, key, count)
            for key, count in objects.items()
            if not self.scalar("SELECT 1 FROM objects WHERE domain=? AND digest=?", domain, key)
        ]
        additional = sum(row[2] for row in new)
        if run_id:
            # Move the existing commitment into this intent atomically, without charging it twice.
            self.measure_job(self.job(project_id, run_id))
            self.sql(
                "UPDATE runs SET reserved_bytes=max(0,reserved_bytes-?) WHERE run_id=?",
                additional,
                run_id,
            )
        self.admit(domain, additional, overhead=overhead(manifest))
        version_id = uid("v")
        self.intent(project_id, request_id, operation, fingerprint, domain, additional, version_id)
        obj = {
            "version_id": version_id,
            "project_id": project_id,
            "public": public,
            "name": name,
            "kind": kind,
            "bytes": manifest["bytes"],
            "digest": manifest["digest"],
            "status": "active",
            "created_at": utc(),
            "pinned": False,
            "origin": origin,
        }
        storage.ingest(source, self.store_path(obj), manifest)
        self.atomic_manifest(self.root / "manifests" / version_id, manifest)
        self.db.execute("BEGIN IMMEDIATE")
        self.db.executemany("INSERT INTO objects VALUES(?,?,?)", new)
        self.sql(
            f"INSERT INTO assets ({ASSET_INFO},manifest,last_use) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            *(obj[k] for k in ASSET_INFO.split(",")),
            encode(manifest),
            time.time(),
        )
        self.audit(
            operation + ".version",
            project_id,
            encode({"version_id": version_id, "domain": domain, "charged_bytes": additional}),
        )
        return self.complete(project_id, request_id, {**obj, "charged_bytes": additional})

    def import_tree(
        self,
        project_id: str,
        name: str,
        source: str,
        request_id: str,
        kind: str = "dataset",
        public: bool = False,
    ):
        path = self.source(project_id, source)
        return self.publish(
            project_id,
            request_id,
            path,
            storage.scan(path),
            name,
            kind,
            public,
            "assets.import_tree",
            "inbox",
        )

    def materialize(self, project_id: str, version_id: str, request_id: str, writable: bool = False):
        op = "assets.materialize"
        obj = self.lookup(project_id, version_id)
        fp = sha(encode([version_id, writable]))
        previous = self.previous(project_id, request_id, op, fp)
        if previous:
            return previous
        manifest = self.check_manifest(obj)
        allow = self.budget(project_id)["available_bytes"] >= obj["bytes"] and self.disk()[
            "available_bytes"
        ] >= obj["bytes"] + overhead(manifest)
        amount = obj["bytes"] if allow else 0
        self.admit(project_id, amount, overhead=overhead(manifest))
        path = self.root / "views" / uid("view")
        self.intent(project_id, request_id, op, fp, project_id, amount, str(path))
        copied = storage.materialize(
            self.store_path(obj), manifest, path, writable=writable, allow_fallback=allow
        )
        self.db.execute("BEGIN IMMEDIATE")
        self.touch(obj)
        self.sql("INSERT INTO views VALUES (?,?,?,?)", project_id, version_id, str(path), copied)
        return self.complete(
            project_id,
            request_id,
            {
                "path": str(path),
                "version_id": version_id,
                "writable": writable,
                "charged_bytes": copied,
            },
        )

    def measure_views(self, project_id: str):
        # Direct writers can bypass the SDK. Charge each changed file conservatively.
        views = self.rows(
            """SELECT v.path, v.bytes as minimum, a.manifest FROM views v JOIN assets a
                        ON v.version_id=a.version_id WHERE v.project_id=?""",
            project_id,
        )
        for view in views:
            base = json.loads(view["manifest"])
            before = {e["path"]: e["sha256"] for e in base["files"]}
            now = storage.scan(Path(view["path"]))
            changed = sum(e["size"] for e in now["files"] if e["sha256"] != before.get(e["path"]))
            self.sql(
                "UPDATE views SET bytes=? WHERE path=?", max(view["minimum"], changed), view["path"]
            )
        return self.budget(project_id)
