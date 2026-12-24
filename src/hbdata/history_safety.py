"""Safe observation-store selection, read-only preflight and opt-in recovery."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
from contextlib import closing
from pathlib import Path

from .catalog import Problem, check
from .monitor_session import private_file

DB = "observations.sqlite"
JOURNAL = DB + "-journal"
RESERVE = 64 * 1024**2
MAX_DATABASE = 256 * 1024**2


def _verify(path):
    info = path.lstat()
    check(
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid(),
        "监控记录目录不安全",
        "unsafe",
        409,
    )


def active(root: Path):
    """Only a complete, explicitly activated generation can supersede the original."""
    current = root
    serial = 0
    for item in root.glob("restored-*"):
        suffix = item.name[len("restored-") :]
        if len(suffix) != 16 or not suffix.isdigit():
            continue
        info = item.lstat()
        check(
            stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077,
            "监控恢复目录不安全",
            "unsafe",
            409,
        )
        ready = item / "verified"
        if ready.is_symlink() or ready.exists():
            _verify(ready)
            if int(suffix) > serial:
                _verify(item / DB)
                current = item
                serial = int(suffix)
    return current


def db_problem(exc):
    code = getattr(exc, "sqlite_errorcode", 0)
    if code == getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", 776) or "readonly database" in str(exc):
        return Problem("recovery_required", "监控库需要回滚，请确认修复监控记录", 409)
    if code & 255 in (5, 6) or "database is locked" in str(exc):
        return Problem("busy", "监控记录正在使用，请稍后重试", 409)
    if code & 255 == 13 or "database or disk is full" in str(exc):
        return Problem("space", "监控库或磁盘空间不足", 507)
    return Problem("database", "监控记录无法读取，已保留原始文件", 503)


def preflight(folder):
    """A normal write must never be the first opener of a hot journal."""
    for name in (DB, JOURNAL):
        p = folder / name
        if p.is_symlink() or p.exists():
            _verify(p)
    for suffix in ("-wal", "-shm"):
        p = folder / (DB + suffix)
        check(not p.exists() and not p.is_symlink(), "监控库存在未识别的附属文件", "unsafe", 409)
    path = folder / DB
    if not path.exists():
        check(not (folder / JOURNAL).exists(), "监控库缺失，已保留原始日志", "database", 503)
        return
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except sqlite3.Error as e:
        raise db_problem(e) from e


def capacity(folder):
    """Bound *actual* page growth and leave room for old pages in the rollback journal."""
    size = (folder / DB).stat().st_size if (folder / DB).exists() else 0
    # Include journal headers and DDL overhead. Do not create a half-empty schema
    # on a nearly full disk, even if the measured inventory lives on another volume.
    free = shutil.disk_usage(folder).free
    cap = min(MAX_DATABASE, free - RESERVE - size - 1024**2)
    return cap if cap >= max(size, 1024**2) else 0


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def recover(root: Path):
    """Caller holds the host writer lock. SQLite touches only the verified private copy."""
    src = active(root)
    try:
        preflight(src)
    except Problem as exc:
        if exc.code != "recovery_required":
            raise
    else:
        raise Problem("invalid", "监控库无需回滚", 409)
    needed = sum((src / x).stat().st_size for x in (DB, JOURNAL))
    check(shutil.disk_usage(root).free > 3 * needed + RESERVE, "空间不足，未执行恢复", "space", 507)
    # The directory stays invisible to readers until the last, exclusive marker creation.
    serial = (
        max(
            (
                int(p.name[-16:])
                for p in root.glob("restored-????????????????")
                if p.name[-16:].isdigit()
            ),
            default=0,
        )
        + 1
    )
    target = root / f"restored-{serial:016d}"
    target.mkdir(mode=0o700)
    for name in (DB, JOURNAL):
        with (
            private_file(src / name, os.O_RDONLY, "rb") as source,
            private_file(target / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, "wb") as out,
        ):
            before = os.fstat(source.fileno())
            shutil.copyfileobj(source, out, 1024**2)
            out.flush()
            os.fsync(out.fileno())
            after = (src / name).lstat()
            check(
                os.path.samestat(before, after)
                and before.st_size == after.st_size
                and before.st_mtime_ns == after.st_mtime_ns,
                "复制时原始账本出现变化",
                "busy",
                409,
            )
    with closing(sqlite3.connect((target / DB).as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("PRAGMA trusted_schema=OFF")
        check(
            db.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
            "恢复校验失败",
            "database",
            503,
        )
        check(
            not db.execute("PRAGMA foreign_key_check").fetchone(), "监控记录关联损坏", "database", 503
        )
        check(
            not db.execute("SELECT 1 FROM projects WHERE custom_limit<=0").fetchone(),
            "项目额度损坏",
            "database",
            503,
        )
        check(
            not db.execute(
                "SELECT 1 FROM points LEFT JOIN samples ON samples.id=points.sample WHERE samples.id IS NULL"
            ).fetchone(),
            "监控样本缺失",
            "database",
            503,
        )
    from .history import History

    with closing(History(target, readonly=True)) as store:
        store.snapshot(0)
    sync_dir(target)
    sync_dir(root)
    with private_file(target / "verified", os.O_CREAT | os.O_EXCL | os.O_WRONLY, "wb") as marker:
        os.fsync(marker.fileno())
    sync_dir(target)
    return {"ok": True}
