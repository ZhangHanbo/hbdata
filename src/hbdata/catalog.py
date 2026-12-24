"""Single-owner catalog and write-ahead intents for external file operations."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

GiB = 1024**3
MAX_BYTES = 2**53 - 1
DEFAULTS = {
    "paused": False,
    "revision": 0,
    "temp_days": 7,
    "cache_days": 30,
    "intermediate_days": 90,
    "quarantine_days": 14,
    "auto_quarantine": False,
    "floor_bytes": 100 * GiB,
    "default_limit_bytes": 5 * GiB,
    "public_limit_bytes": 20 * GiB,
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS config(id INTEGER PRIMARY KEY, body TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projects(
 project_id TEXT PRIMARY KEY, name TEXT NOT NULL, credential TEXT NOT NULL UNIQUE,
 overrides TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS previews(
 id TEXT PRIMARY KEY, project_id TEXT NOT NULL, revision INTEGER NOT NULL,
 changes TEXT NOT NULL, expires REAL NOT NULL, applied INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS assets(
 version_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, public INTEGER NOT NULL,
 name TEXT NOT NULL, kind TEXT NOT NULL, bytes INTEGER NOT NULL, digest TEXT NOT NULL,
 status TEXT NOT NULL, manifest TEXT NOT NULL, created_at TEXT NOT NULL, last_use REAL NOT NULL,
 pinned INTEGER NOT NULL DEFAULT 0, proof TEXT, quarantined_at TEXT, origin TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS by_owner ON assets(project_id,public);
CREATE TABLE IF NOT EXISTS objects(
 domain TEXT NOT NULL, digest TEXT NOT NULL, bytes INTEGER NOT NULL, PRIMARY KEY(domain,digest));
CREATE TABLE IF NOT EXISTS runs(
 run_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, status TEXT NOT NULL, risk TEXT NOT NULL,
 reserved_bytes INTEGER NOT NULL, accounted_bytes INTEGER NOT NULL DEFAULT 0,
 created_at TEXT NOT NULL, heartbeat REAL NOT NULL, input_ids TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS run_usage(run_id TEXT PRIMARY KEY,bytes INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS stages(
 stage_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, run_id TEXT NOT NULL, name TEXT NOT NULL,
 kind TEXT NOT NULL, digest TEXT NOT NULL, status TEXT NOT NULL, version_id TEXT);
CREATE TABLE IF NOT EXISTS handoffs(
 handoff_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, run_id TEXT NOT NULL, backend TEXT NOT NULL,
 target TEXT NOT NULL, attempt_id TEXT NOT NULL, status TEXT NOT NULL, receipt TEXT NOT NULL,
 created_at TEXT NOT NULL, version_id TEXT, UNIQUE(project_id,backend,target,attempt_id));
CREATE TABLE IF NOT EXISTS intents(
 project_id TEXT NOT NULL, request_id TEXT NOT NULL, operation TEXT NOT NULL, fingerprint TEXT NOT NULL,
 status TEXT NOT NULL, domain TEXT NOT NULL, reserved_bytes INTEGER NOT NULL,
 target TEXT NOT NULL, reply TEXT, created_at TEXT NOT NULL, PRIMARY KEY(project_id, request_id));
CREATE TABLE IF NOT EXISTS views(
 project_id TEXT NOT NULL, version_id TEXT NOT NULL, path TEXT NOT NULL UNIQUE, bytes INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS audit(
 id INTEGER PRIMARY KEY, time TEXT NOT NULL, operation TEXT NOT NULL,
 project_id TEXT NOT NULL, message TEXT NOT NULL);
PRAGMA user_version=1;
"""


class Problem(Exception):
    def __init__(self, code, message, status=409, **details):
        self.code, self.message, self.status, self.details = code, message, status, details
        super().__init__(message)


def check(ok, message, code="invalid", status=422, **details):
    if not ok:
        raise Problem(code, message, status, **details)


def uid(prefix):
    return prefix + "_" + secrets.token_hex(12)


def utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def encode(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def sha(data):
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def ident(value):
    check(
        isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}", value),
        "标识需以字母或数字开头，最多 96 个字符",
    )
    return value


def own_dir(path: Path):
    check(path.parent.resolve(strict=True) == path.parent, "父目录包含链接", "unsafe_path", 409)
    path.mkdir(mode=0o700, exist_ok=True)
    check(
        not path.is_symlink() and path.is_dir() and path == path.resolve(strict=True),
        "管理目录被替换或含链接",
        "unsafe_path",
        409,
    )
    return path


REQUIRED_TABLES = frozenset(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", SCHEMA))


# This table is additive. Older v1 catalogs have no clone provenance; account
# for their views as full copies until a new view is made.
AUXILIARY = """
CREATE TABLE IF NOT EXISTS view_clones(
 path TEXT PRIMARY KEY, original_files TEXT NOT NULL);
"""


class Catalog:
    @property
    def db(self):
        # Engine requests have independent rollback domains. Offline tools and
        # single-threaded Jobs users still use the owner connection.
        return getattr(self._request, "connection", self._owner_db)

    def begin_write(self):
        if not self.db.in_transaction:
            self.db.execute("BEGIN IMMEDIATE")

    def __init__(self, root: Path):
        root = Path(root).expanduser().absolute()
        check(
            not root.is_symlink() and root.parent.is_dir() and ".." not in root.parts,
            "请指定可信父目录下的新目录",
        )
        self.root = root.parent.resolve(strict=True) / root.name
        path = own_dir(self.root)
        marker = path / ".hbdata-v1"
        fresh = not marker.exists() and not marker.is_symlink()
        if fresh:
            check(not any(path.iterdir()), "拒绝接管非空目录，请选择全新的专用目录", "unsafe_root", 409)
            path.chmod(0o700)
            with marker.open("x") as fh:
                fh.write("HBData v1\n")
        check(
            path.stat().st_uid == os.getuid() and path.stat().st_mode & 0o077 == 0,
            "数据根必须仅对当前用户可访问",
        )
        for file in (
            marker,
            path / "catalog.sqlite",
            path / "catalog.sqlite-journal",
            path / "admin.token",
            path / ".lock",
        ):
            check(
                not file.is_symlink()
                and (not file.exists() or (file.is_file() and file.stat().st_nlink == 1)),
                "无效的目录账本或身份文件",
                "unsafe_root",
                409,
            )
        check(marker.read_text() == "HBData v1\n", "不支持的数据根版本")
        if not fresh:
            catalog = path / "catalog.sqlite"
            check(
                catalog.is_file()
                and catalog.stat().st_size >= 512
                and (path / "admin.token").is_file()
                and all(
                    (path / part).is_dir()
                    for part in ("runs", "manifests", "objects", "views", "projects")
                ),
                "已有数据根的账本或目录不完整，停止初始化。请从独立备份恢复到新位置",
                "damaged_root",
                409,
            )
        self._lock = (path / ".lock").open("a")
        try:
            fcntl.flock(self._lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._lock.close()
            raise Problem("busy", "此目录已有运行中的服务") from exc
        self.mutex = threading.RLock()
        self._request = threading.local()
        try:
            for component in ("projects", "objects", "runs", "views", "manifests"):
                own_dir(path / component)
            key = path / "admin.token"
            if not key.exists():
                check(not (path / "catalog.sqlite").exists(), "管理员身份文件不可用，暂停写入")
                with key.open("x") as out:
                    key.chmod(0o600)
                    out.write(secrets.token_urlsafe(32))
            self.admin_token = key.read_text().strip()
            check(
                len(self.admin_token) >= 40 and not key.stat().st_mode & 0o077,
                "管理员身份文件权限或内容无效",
            )
            self._layout = {
                p: (p.stat().st_dev, p.stat().st_ino)
                for p in [self.root]
                + [self.root / name for name in ("runs", "manifests", "objects", "views", "projects")]
            }
            self._owner_db = sqlite3.connect(
                path / "catalog.sqlite", isolation_level=None, check_same_thread=False
            )
            self.db.row_factory = sqlite3.Row
            self._layout[path / "catalog.sqlite"] = (
                (path / "catalog.sqlite").stat().st_dev,
                (path / "catalog.sqlite").stat().st_ino,
            )
            check(
                self.db.execute("PRAGMA user_version").fetchone()[0] == (0 if fresh else 1),
                "不支持的目录版本",
            )
            if not fresh:
                existing = {
                    row[0]
                    for row in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                }
                check(
                    REQUIRED_TABLES <= existing
                    and self.scalar("SELECT COUNT(*) FROM config WHERE id=1") == 1,
                    "已有账本不完整，请核验备份",
                    "damaged_root",
                    409,
                )
                check(
                    self.scalar("PRAGMA quick_check") == "ok", "账本完整性检查失败", "damaged_root", 409
                )
            self.db.executescript(
                "PRAGMA foreign_keys=ON; PRAGMA journal_mode=DELETE; PRAGMA synchronous=FULL;"
                + SCHEMA
                + AUXILIARY
            )
            self.db.execute("INSERT OR IGNORE INTO config VALUES (1,?)", (encode(DEFAULTS),))
            self.db.execute("UPDATE intents SET status='interrupted' WHERE status='pending'")
            self.db.execute("UPDATE runs SET status='unknown' WHERE status='running'")
        except BaseException:
            self.close()
            raise

    def validate_layout(self):
        for path, identity in self._layout.items():
            try:
                stat = path.lstat()
            except OSError as exc:
                raise Problem("unsafe_path", "数据目录不可用，已暂停访问") from exc
            check(
                not path.is_symlink() and (stat.st_dev, stat.st_ino) == identity,
                "数据根已变更，已暂停访问",
                "unsafe_path",
                409,
            )

    def close(self):
        with self.mutex:
            if hasattr(self, "db"):
                self.db.close()
            self._lock.close()

    def sql(self, query, *values):
        return self.db.execute(query, values)

    def one(self, query, *values, required=True):
        row = self.sql(query, *values).fetchone()
        if required and row is None:
            raise Problem("not_found", "未找到对象或无权访问", 404)
        return dict(row) if row else None

    def rows(self, query, *values):
        return [dict(r) for r in self.sql(query, *values)]

    def scalar(self, query, *values):
        row = self.sql(query, *values).fetchone()
        return row[0] if row else None

    def config(self):
        return json.loads(self.scalar("SELECT body FROM config WHERE id=1"))

    def audit(self, operation, project_id="", message="完成"):
        self.sql(
            "INSERT INTO audit(time,operation,project_id,message) VALUES(?,?,?,?)",
            utc(),
            operation,
            project_id,
            message,
        )

    def authenticate(self, token):
        if secrets.compare_digest(sha(token), sha(self.admin_token)):
            return None
        result = self.one(
            "SELECT project_id FROM projects WHERE credential=?", sha(token), required=False
        )
        check(result, "请使用有效的本机令牌", "unauthorized", 401)
        return result["project_id"]

    def intent(
        self, project_id, request_id, operation, fingerprint, domain, amount, target, *, physical
    ):
        """Reserve the physical write peak until publication. The logical quota is separate."""
        self.sql(
            "INSERT INTO intents VALUES(?,?,?,?,'pending',?,?,?,?,?)",
            project_id,
            request_id,
            operation,
            fingerprint,
            domain,
            amount,
            target,
            encode({"physical_bytes": physical}),
            utc(),
        )
        self.audit(
            "预算预留",
            project_id,
            encode({"operation": operation, "request_id": request_id, "bytes": amount}),
        )
        if hasattr(self._request, "connection"):
            self._request.intent = (project_id, request_id)
        self.db.commit()

    def complete(self, project_id, request_id, reply):
        self.sql(
            "UPDATE intents SET status='committed',reply=?,reserved_bytes=0 WHERE project_id=? AND request_id=?",
            encode(reply),
            project_id,
            request_id,
        )
        return reply

    def previous(self, project_id, request_id, operation, fingerprint):
        ident(request_id)
        row = self.one(
            "SELECT * FROM intents WHERE project_id=? AND request_id=?",
            project_id,
            request_id,
            required=False,
        )
        if not row:
            return None
        check(
            row["operation"] == operation and row["fingerprint"] == fingerprint,
            "相同请求号已绑定其他内容",
            "conflict",
            409,
        )
        check(
            row["status"] == "committed",
            "先前操作中断，保留现场及额度，请检查恢复记录",
            "interrupted",
            409,
        )
        return json.loads(row["reply"])

    @staticmethod
    def atomic_manifest(path, manifest):
        with path.open("x", encoding="utf-8") as f:
            f.write(encode(manifest))
            f.flush()
            os.fsync(f.fileno())
        descriptor = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
