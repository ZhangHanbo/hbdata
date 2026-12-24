"""Optional one-shot directory reader. Compilation is always an explicit operation."""

from __future__ import annotations

import ctypes as ct
import hashlib
import os
import stat
import sys
from functools import lru_cache
from pathlib import Path

from . import usage
from .scan_limits import Counter, Exhausted, ScanLimits


class _Link(ct.Structure):
    _fields_ = [("inode", ct.c_uint64), ("bytes", ct.c_uint64)]


class _Totals(ct.Structure):
    _fields_ = [
        ("allocated", ct.c_uint64),
        ("files", ct.c_uint64),
        ("count", ct.c_size_t),
        ("capacity", ct.c_size_t),
        ("links", ct.POINTER(_Link)),
        ("link_change_ns", ct.c_uint64),
    ]


_Checkpoint = ct.CFUNCTYPE(ct.c_int, ct.c_size_t, ct.c_size_t)


def build_path() -> tuple[Path, Path]:
    """A source change or platform switch invalidates any previously built binary."""
    source = Path(__file__).resolve().with_name("native_measure.c")
    directory = source.parents[2] / ".lab" / "native"
    digest = hashlib.sha256(source.read_bytes()).hexdigest()[:24]
    target = directory / f"{sys.platform}-{os.uname().machine}-{digest}.so"
    return source, target


def private(path: Path, directory: bool) -> bool:
    info = path.lstat()
    check = stat.S_ISDIR if directory else stat.S_ISREG
    return check(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o022


@lru_cache(maxsize=1)
def _library():
    if sys.platform not in {"darwin", "linux"}:
        return None
    try:
        _, file = build_path()
        if not all(private(p, True) for p in (file.parent.parent, file.parent)) or not private(
            file, False
        ):
            return None
        lib = ct.CDLL(str(file))
        lib.hb_walk.argtypes = [
            ct.c_int,
            ct.POINTER(_Totals),
            ct.POINTER(ct.c_uint64),
            ct.c_size_t,
            ct.c_size_t,
            _Checkpoint,
            ct.c_int,
        ]
        lib.hb_walk.restype = ct.c_int
        lib.hb_free.argtypes = [ct.POINTER(_Totals)]
        lib.hb_free.restype = None
        return lib
    except (OSError, AttributeError, ValueError):
        return None


def available() -> bool:
    return os.environ.get("HBDATA_DISABLE_NATIVE") != "1" and _library() is not None


def _read(lib, path: Path, children: set[str], cancel) -> usage.Reading | None:
    guard = cancel if isinstance(cancel, Counter) else None
    limits = guard.limits if guard else ScanLimits.configured()
    failed = []

    @_Checkpoint
    def checkpoint(entries, links):
        # ctypes callbacks must never leak exceptions across the C boundary.
        try:
            if guard:
                guard.step(entries, links, flush=True)
            return 2 if cancel is not None and cancel.is_set() else 0
        except BaseException as exc:  # noqa: BLE001 - captured and re-raised after C returns
            failed.append(exc)
            return 3

    totals = _Totals()
    fd = usage.open_dir(path)
    try:
        before = os.fstat(fd)
        if getattr(before, "st_flags", 0) & usage.DATALESS:
            return None
        cuts = sorted(i for dev, i in usage.child_ids(children) if dev == before.st_dev)
        array = (ct.c_uint64 * len(cuts))(*cuts)
        # The supervised reader pool already provides bounded concurrency.
        split = not guard and os.environ.get("HBDATA_NATIVE_THREADS") != "1"
        status = lib.hb_walk(fd, ct.byref(totals), array, len(cuts), limits.links, checkpoint, split)
        if failed:
            raise failed[0]
        if status == 3:
            raise Exhausted("达到本轮硬链接上限")
        if status == 2 or (cancel is not None and cancel.is_set()):
            raise InterruptedError
        if status != 0:
            return None
        after = path.lstat()
        if (before.st_dev, before.st_ino, before.st_mtime_ns) != (
            after.st_dev,
            after.st_ino,
            after.st_mtime_ns,
        ):
            return None
        links = {}
        for i in range(totals.count):
            link = totals.links[i]
            if links.setdefault(link.inode, link.bytes) != link.bytes:
                return None
        return usage.Reading(
            allocated=totals.allocated,
            files=totals.files,
            device=before.st_dev,
            links=links,
            link_change_ns=totals.link_change_ns,
            present=True,
        )
    finally:
        lib.hb_free(ct.byref(totals))
        os.close(fd)


def measure_fast(path: Path, children: set[str], cancel=None) -> usage.Reading:
    """Never reuse partial native results. The reference reader classifies all failures."""
    if available():
        if cancel is not None and cancel.is_set():
            raise InterruptedError
        try:
            result = _read(_library(), path, children, cancel)
        except InterruptedError:
            raise
        except (OSError, ValueError, ct.ArgumentError):
            result = None
        if result is not None:
            return result
    return usage.measure(path, children, cancel)
