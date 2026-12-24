"""Offline, non-overwriting backups. Both operations require trusted local paths."""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import sqlite3
from contextlib import closing, contextmanager
from pathlib import Path

from . import storage
from .catalog import DEFAULTS, REQUIRED_TABLES, Problem, encode, ident, sha, utc

MARKER = ".hbdata-v1"
HEADER = "HBData v1\n"
ROOT_FILES = {".lock", "admin.token", "catalog.sqlite"}
ROOT_DIRS = {"projects", "objects", "manifests", "views", "runs"}


class RecoveryError(Exception):
    """The source is not safe to snapshot or the candidate restore is incomplete."""


def _require(ok, message):
    if not ok:
        raise RecoveryError(message)


def _path(value):
    # Map only macOS system aliases. No user-controlled symlink is canonicalized.
    return Path("/", *storage._parts(Path(value).expanduser()))


def _private(directory):
    with storage._root(directory) as fd:
        info = os.fstat(fd)
        _require(
            info.st_uid == os.getuid() and not info.st_mode & 0o077, "只接受当前用户的专用私有目录"
        )


def _read(directory, name):
    with (
        storage._root(directory) as root,
        storage._regular(root, name) as fd,
        os.fdopen(os.dup(fd), "r", encoding="utf-8", newline="") as stream,
    ):
        return stream.read()


def _write(directory, name, value):
    with storage._root(directory) as root:
        fd = os.open(name, storage._CREATE, 0o600, dir_fd=root)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.fsync(root)


@contextmanager
def _locked(root, snapshot=False):
    _private(root)
    with storage._root(root) as fd:
        expected = ROOT_DIRS | ROOT_FILES | (set() if snapshot else {MARKER})
        _require(set(os.listdir(fd)) == expected, "目录结构未知或存在数据库日志，请先完成离线核对")
        with storage._regular(fd, ".lock") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RecoveryError("目录正在使用，暂停并关闭本机服务后再备份") from exc
            if not snapshot:
                _require(_read(root, MARKER) == HEADER, "数据根版本不匹配")
            _require(
                not storage._stat(fd, "admin.token").st_mode & 0o077
                and len(_read(root, "admin.token").strip()) >= 40,
                "管理员身份文件不可用",
            )
            yield


def _fresh(source, target):
    storage._disjoint(source, target)
    with storage._root(target.parent) as fd:
        storage._component(target.name)
        try:
            storage._stat(fd, target.name)
        except FileNotFoundError:
            return
        raise RecoveryError("目标必须是尚不存在的新目录")


def _mkdir(path):
    with storage._root(path.parent) as fd:
        os.mkdir(path.name, 0o700, dir_fd=fd)
        os.fsync(fd)
    _private(path)


def _inventory(path):
    tree = storage.scan(path)
    _require(ROOT_DIRS.issubset(tree["directories"]), "缺少管理目录")
    # The transport holds the marker in its receipt, so an incomplete copy or
    # backup payload can never accidentally be opened as a live service root.
    return storage._manifest(tree["directories"], [e for e in tree["files"] if e["path"] != MARKER])


def _capacity(source, parent, tree, floor):
    free = shutil.disk_usage(parent).free
    db_size = (source / "catalog.sqlite").stat().st_size
    margin = 16 * 1024**2 + db_size + 8192 * (len(tree["files"]) + len(tree["directories"]))
    _require(free >= floor + tree["bytes"] + margin, "可用空间不足以保留完整副本和全机保护余量")


def _copy(source, target, tree, floor):
    _capacity(source, target.parent, tree, floor)
    _mkdir(target)
    with storage._root(source) as src, storage._root(target) as dst:
        for directory in tree["directories"]:
            *parts, leaf = directory.split("/")
            with storage._descend(dst, parts) as parent:
                os.mkdir(leaf, 0o700, dir_fd=parent)
        for entry in tree["files"]:
            *parts, name = entry["path"].split("/")
            with (
                storage._descend(src, parts) as old,
                storage._regular(old, name) as original,
                storage._descend(dst, parts) as new,
            ):
                _require(shutil.disk_usage(target).free >= floor + entry["size"], "全机余量已变化")
                mode = os.fstat(original).st_mode & 0o700
                output = os.open(name, storage._CREATE, 0o600, dir_fd=new)
                try:
                    storage._check(original, entry, output=output)
                    os.fchmod(output, mode)
                    os.fsync(output)
                finally:
                    os.close(output)
        for directory in reversed(tree["directories"]):
            with (
                storage._descend(src, directory.split("/")) as old,
                storage._descend(dst, directory.split("/")) as new,
            ):
                os.fchmod(new, os.fstat(old).st_mode & 0o700)
                os.fsync(new)
        os.fsync(dst)
    _require(
        _inventory(target) == tree and _inventory(source) == tree, "副本校验失败或复制期间源目录已变化"
    )


def _db(root, writable=False):
    flags = "mode=rw" if writable else "mode=ro&immutable=1"
    db = sqlite3.connect((root / "catalog.sqlite").as_uri() + "?" + flags, uri=True)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA trusted_schema=OFF")
    db.execute("PRAGMA temp_store=MEMORY")
    if writable:
        # Only a new unservable target is edited, never the source or backup.
        db.execute("PRAGMA journal_mode=MEMORY")
        db.execute("PRAGMA synchronous=FULL")
    return db


def _paths(db, old, tree, new=None):
    directories = set(tree["directories"])

    def move(value, prefix):
        path = Path(value)
        _require(path.is_relative_to(old / prefix) and ".." not in path.parts, "登记路径不属于此数据根")
        rel = path.relative_to(old)
        _require(str(rel) in directories, "登记路径已移动或目录缺失")
        return str((new or old) / rel)

    totals, outputs = {}, {}
    if new:
        for e in tree["files"]:
            parts = e["path"].split("/", 3)
            prefix = "/".join(parts[:2])
            totals[prefix] = totals.get(prefix, 0) + e["size"]
            if len(parts) == 4 and parts[0] == "runs" and parts[2] in ("work", "output"):
                outputs[prefix] = outputs.get(prefix, 0) + e["size"]
    has_clones = db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='view_clones'"
    ).fetchone()
    if new:
        # Rebase incomplete materializations without publishing their contents.
        for item in db.execute("""SELECT rowid,target FROM intents WHERE operation='assets.materialize'
             AND status IN ('pending','interrupted')""").fetchall():
            original = Path(item["target"])
            _require(original.parent == old / "views", "中断的副本路径越界")
            db.execute(
                "UPDATE intents SET target=? WHERE rowid=?",
                (str(new / "views" / ident(original.name)), item["rowid"]),
            )

    for row in db.execute("SELECT path FROM views").fetchall():
        view = move(row["path"], "views")
        if new:
            logical = totals.get(str(Path(row["path"]).relative_to(old)), 0)
            db.execute("UPDATE views SET path=?,bytes=? WHERE path=?", (view, logical, row["path"]))
            if has_clones:
                # Offline recovery is a full byte copy, including original APFS clones.
                db.execute(
                    "UPDATE view_clones SET path=?,original_files='{}' WHERE path=?",
                    (view, row["path"]),
                )
    for row in db.execute(
        "SELECT rowid, project_id, operation, reply, target FROM intents WHERE status='committed'"
    ).fetchall():
        reply = json.loads(row["reply"])
        target = row["target"]
        if row["operation"] == "assets.materialize":
            _require(target == reply["path"], "视图回执路径不一致")
            target = reply["path"] = move(target, "views")
            view = db.execute(
                "SELECT bytes FROM views WHERE project_id=? AND path=? AND version_id=?",
                (row["project_id"], target, reply["version_id"]),
            ).fetchone()
            _require(view, "视图回执找不到对应的工作副本")
            if new:
                reply["charged_bytes"] = view["bytes"]
        elif row["operation"] == "runs.begin":
            run = "runs/" + ident(target)
            job = db.execute(
                "SELECT input_ids FROM runs WHERE project_id=? AND run_id=?",
                (row["project_id"], target),
            ).fetchone()
            _require(
                job
                and reply["run_id"] == target
                and set(reply["inputs"]) == set(json.loads(job["input_ids"])),
                "任务回执引用无效",
            )
            for key in ("path", "output", "work"):
                expected = old / run if key == "path" else old / run / key
                _require(Path(reply[key]) == expected, "任务回执路径不一致")
                reply[key] = move(reply[key], run)
            for key, path in reply["inputs"].items():
                _require(Path(path) == old / run / "inputs" / ident(key), "任务输入路径不一致")
                reply["inputs"][key] = move(path, run + "/inputs")
            if new:
                # A recovery copy can include changes since the last heartbeat.
                # Do not charge those files again when the task is reconciled.
                produced = outputs.get(run, 0)
                prior = db.execute("SELECT bytes FROM run_usage WHERE run_id=?", (target,)).fetchone()
                spent = max(0, produced - (prior[0] if prior else 0))
                db.execute(
                    "UPDATE runs SET accounted_bytes=?,reserved_bytes=max(0,reserved_bytes-?) WHERE run_id=?",
                    (totals.get(run, 0), spent, target),
                )
                db.execute(
                    """INSERT INTO run_usage VALUES(?,?) ON CONFLICT(run_id)
                             DO UPDATE SET bytes=excluded.bytes""",
                    (target, produced),
                )
        elif row["operation"] == "outputs.stage":
            _require(
                reply["stage_id"] == target
                and db.execute(
                    "SELECT 1 FROM stages WHERE project_id=? AND stage_id=? AND digest=?",
                    (row["project_id"], target, reply["digest"]),
                ).fetchone(),
                "暂存回执引用无效",
            )
            continue
        else:
            _require(not Path(target).is_absolute(), "存在未知的本地绝对路径")
            _require(
                reply["version_id"] == target
                and db.execute(
                    "SELECT 1 FROM assets WHERE project_id=? AND version_id=? AND digest=?",
                    (row["project_id"], target, reply["digest"]),
                ).fetchone(),
                "发布回执引用无效",
            )
            continue
        if new:
            db.execute(
                "UPDATE intents SET target=?,reply=? WHERE rowid=?",
                (target, encode(reply), row["rowid"]),
            )


def _references(db, tree, original, recovery_only):
    """v1 intentionally predates SQL foreign keys; check the application links too."""
    tables = {row[0] for row in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
    _require(REQUIRED_TABLES <= tables, "缺少受管账本表")
    dirs = set(tree["directories"])
    for project in db.execute("SELECT * FROM projects"):
        pid = ident(project["project_id"])
        _require(f"projects/{pid}/inbox" in dirs, f"项目 {pid} 缺少收件目录")
        config = json.loads(project["overrides"])
        _require(
            isinstance(config, dict)
            and type(config.get("limit_bytes", 1)) is int
            and config.get("limit_bytes", 1) > 0,
            f"项目 {pid} 的预算设置不可用",
        )
    for table in ("assets", "runs", "views", "stages", "handoffs", "intents"):
        _require(
            not db.execute(
                f"SELECT 1 FROM {table} t LEFT JOIN projects p USING(project_id) WHERE p.project_id IS NULL LIMIT 1"
            ).fetchone(),
            f"{table} 引用了不存在的项目",
        )
    _require(
        not db.execute("""SELECT 1 FROM views v LEFT JOIN assets a USING(version_id)
           WHERE a.version_id IS NULL OR (a.project_id<>v.project_id AND a.public=0) LIMIT 1""").fetchone(),
        "工作副本引用无效",
    )
    for view in db.execute("SELECT path FROM views"):
        _require(Path(view["path"]).parent == original / "views", "工作副本路径与数据根不匹配")
    for run in db.execute("SELECT * FROM runs"):
        prefix = "runs/" + ident(run["run_id"])
        _require(
            all(f"{prefix}/{name}" in dirs for name in ("inputs", "work", "output")),
            f"任务目录缺失，{prefix}",
        )
        keys = json.loads(run["input_ids"])
        _require(isinstance(keys, list), "任务输入列表无效")
        for key in keys:
            _require(
                f"{prefix}/inputs/{ident(key)}" in dirs
                and db.execute(
                    "SELECT 1 FROM assets WHERE version_id=? AND (project_id=? OR public=1)",
                    (key, run["project_id"]),
                ).fetchone(),
                f"任务输入缺失，{prefix}",
            )
    for table, status in (("stages", "published"), ("handoffs", "received")):
        _require(
            not db.execute(
                f"""SELECT 1 FROM {table} t
             LEFT JOIN runs r ON t.run_id=r.run_id AND t.project_id=r.project_id
             LEFT JOIN assets a ON a.version_id=t.version_id AND a.project_id=t.project_id
             WHERE r.run_id IS NULL OR (t.status=? AND a.version_id IS NULL)
             OR (t.status<>? AND t.version_id IS NOT NULL) LIMIT 1""",
                (status, status),
            ).fetchone(),
            f"{table} 的任务或版本引用无效",
        )
    _require(type(recovery_only) is bool, "请明确选择备份类型")
    if not recovery_only:
        for query in (
            "SELECT 1 FROM runs WHERE status NOT IN ('succeeded','failed','cancelled') OR reserved_bytes!=0",
            "SELECT 1 FROM intents WHERE status NOT IN ('committed','preserved') OR (status='committed' AND reserved_bytes!=0)",
            "SELECT 1 FROM handoffs WHERE status NOT IN ('received','failed','preserved')",
            "SELECT 1 FROM stages WHERE status NOT IN ('published','aborted')",
        ):
            _require(not db.execute(query).fetchone(), "存在未完成任务、交接或未结算操作")


def _inspect(root, original, tree, *, recovery_only=False):
    with closing(_db(root)) as db:
        _require(db.execute("PRAGMA user_version").fetchone()[0] == 1, "不支持的目录账本版本")
        _require([r[0] for r in db.execute("PRAGMA integrity_check")] == ["ok"], "账本完整性检查失败")
        _require(not db.execute("PRAGMA foreign_key_check").fetchone(), "账本外键损坏")
        _require(
            not db.execute("SELECT 1 FROM sqlite_schema WHERE type IN ('view','trigger')").fetchone(),
            "账本存在未知视图或触发器",
        )
        _references(db, tree, original, recovery_only)
        _paths(db, original, tree)
        registered = {
            (r["domain"], r["digest"]): r["bytes"] for r in db.execute("SELECT * FROM objects")
        }
        seen = set()
        for row in db.execute("SELECT * FROM assets"):
            manifest = json.loads(row["manifest"])
            domain = "public" if row["public"] else ident(row["project_id"])
            _require(
                row["digest"] == manifest["digest"]
                and row["bytes"] == manifest["bytes"]
                and _read(root / "manifests", ident(row["version_id"])) == row["manifest"],
                "独立清单与账本不一致",
            )
            storage._validate(manifest)
            for entry in manifest["files"]:
                key = (domain, entry["sha256"])
                _require(registered.get(key) == entry["size"], "对象账本与清单不一致")
            # _inventory already hashed this exact tree. The copy has its own
            # independent inventory check. Verify one object per domain/digest
            # per inspection even if hundreds of versions reference that file.
            fresh = [entry for entry in manifest["files"] if (domain, entry["sha256"]) not in seen]
            if fresh or not manifest["files"]:
                subset = storage._manifest(manifest["directories"], fresh)
                storage.verify(root / "objects" / domain / "sha256", subset)
                seen.update((domain, e["sha256"]) for e in fresh)
        _require(len(seen) == len(registered), "账本存在无所属版本的对象")
        cfg = json.loads(db.execute("SELECT body FROM config WHERE id=1").fetchone()[0])
        _require(isinstance(cfg, dict) and DEFAULTS.keys() <= cfg.keys(), "缺少全局策略字段")
        _require(type(cfg["floor_bytes"]) is int and cfg["floor_bytes"] > 0, "保护余量无效")
        return cfg


def backup(source: Path, destination: Path, *, recovery_only: bool = False) -> dict:
    root, target = _path(source), _path(destination)
    _fresh(root, target)
    with _locked(root):
        tree = _inventory(root)
        config = _inspect(root, root, tree, recovery_only=recovery_only)
        _capacity(root, target.parent, tree, config["floor_bytes"])
        _mkdir(target)
        payload = target / "payload"
        _copy(root, payload, tree, config["floor_bytes"])
        _inspect(payload, root, tree, recovery_only=recovery_only)
        receipt = {
            "marker": HEADER,
            "recovery_only": recovery_only,
            "root": str(root),
            "digest": tree["digest"],
            "bytes": tree["bytes"],
            "created": utc(),
        }
        checksum = sha(encode(receipt))
        _write(target, "receipt.json", encode({"receipt": receipt, "sha256": checksum}))
        return {
            "snapshot": str(target),
            "bytes": tree["bytes"],
            "sha256": checksum,
            "recovery_only": recovery_only,
        }


def restore(
    source: Path, destination: Path, expected_sha256: str | None = None, *, recovery_only: bool = False
) -> dict:
    snapshot, target = _path(source), _path(destination)
    _fresh(snapshot, target)
    _private(snapshot)
    _require(
        set(snapshot.iterdir()) == {snapshot / "payload", snapshot / "receipt.json"}, "未知的备份目录"
    )
    packet = json.loads(_read(snapshot, "receipt.json"))
    receipt = packet["receipt"]
    checksum = sha(encode(receipt))
    _require(receipt["marker"] == HEADER and packet["sha256"] == checksum, "备份回执校验失败")
    _require(expected_sha256 is None or expected_sha256 == checksum, "备份摘要与外部记录不一致")
    _require(
        receipt.get("recovery_only", False) is recovery_only,
        "故障现场副本仅可显式使用 --recovery-only 恢复，需独立核实未结算操作",
    )
    original = Path(receipt["root"])
    _require(original.is_absolute() and ".." not in original.parts, "源数据根无效")
    storage._disjoint(original, target)
    payload = snapshot / "payload"
    with _locked(payload, snapshot=True):
        tree = _inventory(payload)
        _require(
            tree["digest"] == receipt["digest"] and tree["bytes"] == receipt["bytes"], "备份内容已变化"
        )
        cfg = _inspect(payload, original, tree, recovery_only=recovery_only)
        _copy(payload, target, tree, cfg["floor_bytes"])
        with closing(_db(target, writable=True)) as db, db:
            _paths(db, original, tree, target)
            if recovery_only:
                db.execute("UPDATE runs SET status='unknown' WHERE status='running'")
                db.execute("UPDATE intents SET status='interrupted' WHERE status='pending'")
            cfg.update(paused=True, auto_quarantine=False, revision=cfg["revision"] + 1)
            db.execute("UPDATE config SET body=? WHERE id=1", (encode(cfg),))
            for row in db.execute("SELECT project_id, overrides FROM projects").fetchall():
                local = json.loads(row["overrides"])
                if local.get("auto_quarantine"):
                    local["auto_quarantine"] = False
                    db.execute(
                        "UPDATE projects SET overrides=? WHERE project_id=?",
                        (encode(local), row["project_id"]),
                    )
            db.execute(
                "INSERT INTO audit(time,operation,project_id,message) VALUES(?,?,?,?)",
                (utc(), "backup.restore", "", checksum),
            )
        with (target / "catalog.sqlite").open("rb") as file:
            os.fsync(file.fileno())
        actual = _inspect(target, target, _inventory(target), recovery_only=recovery_only)
        _require(actual["paused"] and not actual["auto_quarantine"], "未能安全暂停恢复后的自动处理")
        _write(target, MARKER, HEADER)
        return {
            "restored": str(target),
            "recovery_only": recovery_only,
            "paused": True,
            "auto_quarantine": False,
            "sha256": checksum,
        }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="operation", required=True)
    for name in ("backup", "restore"):
        command = commands.add_parser(name)
        command.add_argument("source", type=Path)
        command.add_argument("destination", type=Path)
        command.add_argument(
            "--recovery-only", action="store_true", help="仅供故障恢复，保留未结算现场并显式标注"
        )
        if name == "restore":
            command.add_argument("--sha256", help="External receipt digest")
    args = parser.parse_args()
    try:
        if args.operation == "backup":
            result = backup(args.source, args.destination, recovery_only=args.recovery_only)
        else:
            result = restore(
                args.source, args.destination, args.sha256, recovery_only=args.recovery_only
            )
    except (
        RecoveryError,
        storage.StorageError,
        Problem,
        OSError,
        sqlite3.Error,
        ValueError,
        KeyError,
        TypeError,
    ) as exc:
        parser.exit(1, f"操作中止，{exc}\n")
    print(encode(result))


if __name__ == "__main__":
    main()
