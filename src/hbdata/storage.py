"""File-level, domain-scoped immutable store. The caller owns policy and reservations.

Pass a private store root per authorization domain. Only ordinary frozen trees
are supported. No symlinks, hard links, special files, or ambiguous names.
Never use a failed destination or partial object as a committed version.
"""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import secrets
import stat
import sys
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from functools import wraps
from pathlib import Path

_HEX = re.compile("[0-9a-f]{64}")
_DIRECTORY = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
_READ = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
_CREATE = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
_CHUNK = 1024 * 1024
_LIBC = ctypes.CDLL(None, use_errno=True)


class StorageError(Exception):
    """A storage operation failed. Do not advertise the output as committed."""


def _protected(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (OSError, TypeError, ValueError, KeyError, OverflowError, RecursionError) as exc:
            raise StorageError(f"存储操作失败，{exc}") from exc

    return wrapped


def _digest(value: str) -> str:
    if not isinstance(value, str) or _HEX.fullmatch(value) is None:
        raise StorageError("无效的 SHA-256 摘要")
    return value


@_protected
def object_path(store: Path, digest: str) -> Path:
    """For accounting and diagnostics. Use verify/materialize for validated reads."""
    digest = _digest(digest)
    return Path(store) / digest[:2] / digest


def _component(name: str) -> str:
    if (
        not name
        or name in (".", "..")
        or any(c in name for c in ("/", "\\", ":"))
        or any(unicodedata.category(c) in {"Cc", "Cs"} for c in name)
    ):
        raise StorageError("目录包含不安全或非法的文件名")
    return name


def _parts(path: Path) -> tuple[str, ...]:
    absolute = Path(path).absolute()
    if absolute.anchor != "/" or ".." in absolute.parts:
        raise StorageError("根路径不允许向上跳转")
    parts = absolute.parts[1:]
    # macOS supplies /var and /tmp as system symlinks. Do not resolve user links.
    if sys.platform == "darwin" and parts[:1] in (("var",), ("tmp",)):
        parts = ("private", *parts)
    return parts


def _disjoint(left: Path, right: Path) -> None:
    def normalized(path):
        return tuple(unicodedata.normalize("NFC", part).casefold() for part in _parts(path))

    a, b = normalized(left), normalized(right)
    common = min(len(a), len(b))
    if a[:common] == b[:common]:
        raise StorageError("数据源、对象库与工作副本不能位于彼此内部")


@contextmanager
def _descend(fd: int, parts: tuple[str, ...] | list[str], *, create=False) -> Iterator[int]:
    """Anchor each lookup in an open directory. Never resolve an entire user path."""
    current = os.dup(fd)
    try:
        for part in parts:
            _component(part)
            if create:
                try:
                    os.mkdir(part, mode=0o700, dir_fd=current)
                except FileExistsError:
                    pass
                else:
                    os.fsync(current)
            child = os.open(part, _DIRECTORY, dir_fd=current)
            os.close(current)
            current = child
        yield current
    finally:
        os.close(current)


@contextmanager
def _root(path: Path, *, create=False) -> Iterator[int]:
    anchor = os.open("/", _DIRECTORY)
    try:
        with _descend(anchor, _parts(path), create=create) as fd:
            yield fd
    finally:
        os.close(anchor)


def _version(info: os.stat_result) -> tuple:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _stat(parent: int, name: str) -> os.stat_result:
    return os.stat(name, dir_fd=parent, follow_symlinks=False)


@contextmanager
def _regular(parent: int, name: str, *, immutable=False) -> Iterator[int]:
    before = _stat(parent, name)
    if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
        raise StorageError("仅支持无硬链接的普通文件")
    if immutable and stat.S_IMODE(before.st_mode) != 0o400:
        raise StorageError("只读对象的权限已改变")
    fd = os.open(name, _READ, dir_fd=parent)
    try:
        if _version(before) != _version(os.fstat(fd)):
            raise StorageError("打开文件时源对象发生变化")
        yield fd
        if _version(before) != _version(os.fstat(fd)) or _version(before) != _version(
            _stat(parent, name)
        ):
            raise StorageError("读取期间文件发生变化")
    finally:
        os.close(fd)


def _hash(fd: int, *, output: int | None = None, limit: int) -> str:
    """Stream data, bounding writes even if the source grows mid-read."""
    digest = hashlib.sha256()
    total = 0
    while chunk := os.read(fd, min(limit - total + 1, _CHUNK)):
        total += len(chunk)
        if total > limit:
            raise StorageError("文件超出清单长度")
        digest.update(chunk)
        if output is not None:
            data = memoryview(chunk)
            while data:
                count = os.write(output, data)
                if count == 0:
                    raise StorageError("写入未完成")
                data = data[count:]
    if total != limit:
        raise StorageError("文件长度与清单不一致")
    return digest.hexdigest()


def _check(fd: int, entry: dict, *, output: int | None = None) -> None:
    if _hash(fd, output=output, limit=entry["size"]) != entry["sha256"]:
        raise StorageError(f"内容校验失败，{entry['path']}")


def _manifest(dirs: list[str], files: list[dict]) -> dict:
    value = {
        "schema": 1,
        "directories": sorted(dirs),
        "files": sorted(files, key=lambda item: item["path"]),
        "bytes": sum(entry["size"] for entry in files),
    }
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    value["digest"] = hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return value


def _validate(value: dict) -> None:
    if (
        not isinstance(value, dict)
        or type(value.get("schema")) is not int
        or type(value.get("bytes")) is not int
        or not isinstance(value.get("directories"), list)
        or not isinstance(value.get("files"), list)
    ):
        raise StorageError("清单格式不正确")
    dirs = value["directories"]
    files = value["files"]
    seen = set()
    directory_names = {""}

    def register(path):
        if not isinstance(path, str):
            raise StorageError("清单路径必须为字符串")
        parent, _, name = path.rpartition("/")
        if path.startswith("/") or parent not in directory_names:
            raise StorageError("清单路径不能越界，且必须包含全部父目录")
        _component(name)
        normalized = unicodedata.normalize("NFC", path).casefold()
        if normalized in seen:
            raise StorageError("清单内路径存在大小写或 Unicode 冲突")
        seen.add(normalized)

    for directory in dirs:
        register(directory)
        directory_names.add(directory)
    for entry in files:
        if (
            not isinstance(entry, dict)
            or set(entry) != {"path", "size", "sha256", "executable"}
            or type(entry["size"]) is not int
            or entry["size"] < 0
            or type(entry["executable"]) is not bool
        ):
            raise StorageError("文件记录格式不正确")
        register(entry["path"])
        _digest(entry["sha256"])
    if value != _manifest(dirs, files):
        raise StorageError("清单结构、顺序或摘要不一致")


def _walk(root: int, visit) -> list[str]:
    dirs = []

    def walk(fd: int, prefix: str) -> None:
        before = _version(os.fstat(fd))
        seen = set()
        for name in sorted(os.listdir(fd)):
            path = prefix + _component(name)
            key = unicodedata.normalize("NFC", name).casefold()
            if key in seen:
                raise StorageError(f"目录内文件名冲突，{path}")
            seen.add(key)
            info = _stat(fd, name)
            if info.st_dev != before[0]:
                raise StorageError("输入树不能跨越挂载点")
            if stat.S_ISDIR(info.st_mode):
                dirs.append(path)
                with _descend(fd, [name]) as child:
                    if _version(info) != _version(os.fstat(child)):
                        raise StorageError("打开目录时源目录发生变化")
                    walk(child, path + "/")
            else:
                with _regular(fd, name) as source:
                    visit(source, path, os.fstat(source))
        if before != _version(os.fstat(fd)):
            raise StorageError("扫描期间目录发生变化")

    walk(root, "")
    return dirs


@_protected
def scan(source: Path) -> dict:
    """Return a canonical snapshot of paths, content digests and executable bits."""
    files = []

    def record(fd: int, path: str, info: os.stat_result):
        files.append(
            {
                "path": path,
                "size": info.st_size,
                "sha256": _hash(fd, limit=info.st_size),
                "executable": bool(info.st_mode & stat.S_IXUSR),
            }
        )

    with _root(source) as root:
        return _manifest(_walk(root, record), files)


def _publish(directory: int, temporary: str, digest: str) -> None:
    """Atomically install a finished file without replacing a racing writer."""
    if sys.platform == "darwin":
        rename, flag = _LIBC.renameatx_np, 0x00000004  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(_LIBC, "renameat2"):
        rename, flag = _LIBC.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise StorageError("当前系统不支持无覆盖原子发布")
    result = rename(directory, temporary.encode(), directory, digest.encode(), flag)
    if result:
        code = ctypes.get_errno()
        if code != errno.EEXIST:
            raise OSError(code, os.strerror(code))
        # Leave the uncommitted staging file for accounting and reconciliation.
    os.fsync(directory)


def _put(store: int, source: int, entry: dict, authorized: set[str] | None) -> None:
    digest = entry["sha256"]
    with _descend(store, [digest[:2]], create=True) as parent:
        try:
            _stat(parent, digest)
        except FileNotFoundError:
            if authorized is not None and digest not in authorized:
                raise StorageError("已登记对象缺失，未预留修复空间，请先核对账本")
            temporary = ".pending-" + secrets.token_hex(16)
            output = os.open(temporary, _CREATE, 0o600, dir_fd=parent)
            try:
                _check(source, entry, output=output)
                os.fchmod(output, 0o400)
                os.fsync(output)
            finally:
                os.close(output)
            _publish(parent, temporary, digest)
        else:
            _check(source, entry)
        with _regular(parent, digest, immutable=True) as stored:
            _check(stored, entry)


@_protected
def ingest(source: Path, store: Path, manifest: dict, authorized: set[str] | None = None) -> None:
    """Re-read the frozen input and publish only content matching its manifest."""
    _validate(manifest)
    _disjoint(source, store)
    pending = {entry["path"]: entry for entry in manifest["files"]}
    with _root(source) as root, _root(store, create=True) as destination:

        def put(fd: int, path: str, info: os.stat_result):
            entry = pending.pop(path, None)
            if (
                entry is None
                or entry["size"] != info.st_size
                or entry["executable"] != bool(info.st_mode & stat.S_IXUSR)
            ):
                raise StorageError(f"输入文件与清单不匹配，{path}")
            _put(destination, fd, entry, authorized)
            if authorized is not None:
                # A digest is reserved once, even if multiple input paths refer to it.
                authorized.discard(entry["sha256"])

        directories = _walk(root, put)
    if pending or sorted(directories) != manifest["directories"]:
        raise StorageError("输入树与清单不一致")


@contextmanager
def _object(store: int, entry: dict) -> Iterator[int]:
    digest = entry["sha256"]
    with _descend(store, [digest[:2]]) as parent, _regular(parent, digest, immutable=True) as fd:
        if os.fstat(fd).st_size != entry["size"]:
            raise StorageError("对象大小与清单不符")
        yield fd


@_protected
def check_registered(store: Path, registered: dict[str, int]) -> None:
    """Fail closed before reservation if the catalog disagrees with stored files."""
    if not registered:
        return
    with _root(store) as root:
        for key, count in registered.items():
            with _object(root, {"sha256": _digest(key), "size": count}):
                pass


@_protected
def view_bytes(path: Path, original_clones: dict) -> int:
    """Bill every file except an unchanged clone created by this service."""
    total = 0

    def visit(fd, name, info):
        nonlocal total
        if original_clones.get(name) != list(_version(info)):
            total += info.st_size

    with _root(path) as root:
        _walk(root, visit)
    return total


@_protected
def verify(store: Path, manifest: dict) -> None:
    """Verify the tree digest and every referenced immutable object."""
    _validate(manifest)
    with _root(store) as root:
        checked = set()
        for entry in manifest["files"]:
            identity = (entry["sha256"], entry["size"])
            if identity not in checked:
                with _object(root, entry) as fd:
                    _check(fd, entry)
                checked.add(identity)


def _clone(source: int, parent: int, name: str) -> bool:
    if sys.platform != "darwin" or not hasattr(_LIBC, "fclonefileat"):
        return False
    # fclonefileat reads a validated fd, not a re-resolved path.
    result = _LIBC.fclonefileat(source, parent, os.fsencode(name), 2)  # CLONE_NOOWNERCOPY
    if result == 0:
        return True
    code = ctypes.get_errno()
    if code in {errno.EXDEV, errno.ENOTSUP, errno.ENOSYS, errno.EOPNOTSUPP}:
        return False
    raise OSError(code, os.strerror(code))


def _replicate(
    source: int,
    parent: int,
    entry: dict,
    writable: bool,
    clone: bool,
    allow_fallback: bool,
    originals: dict | None,
) -> int:
    name = entry["path"].rsplit("/", 1)[-1]
    cloned = clone and _clone(source, parent, name)
    if not cloned and not allow_fallback:
        raise StorageError("无法使用写时复制，完整复制须另行预留空间")
    output = os.open(name, _READ if cloned else _CREATE, 0o600, dir_fd=parent)
    try:
        info = os.fstat(output)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise StorageError("工作副本类型不正确")
        if not cloned:
            _check(source, entry, output=output)
            os.lseek(output, 0, os.SEEK_SET)
        _check(output, entry)
        mode = 0o400 | (0o200 if writable else 0) | (0o100 if entry["executable"] else 0)
        os.fchmod(output, mode)
        os.fsync(output)
        version = _version(os.fstat(output))
        if version != _version(_stat(parent, name)):
            raise StorageError("工作副本在校验时发生变化")
        if cloned and originals is not None:
            originals[entry["path"]] = list(version)
    finally:
        os.close(output)
    return 0 if cloned else entry["size"]


@_protected
def materialize(
    store: Path,
    manifest: dict,
    destination: Path,
    *,
    writable: bool = False,
    clone: bool = True,
    allow_fallback: bool = True,
    originals: dict | None = None,
) -> int:
    """Return full-copy logical bytes. Reserve them or set allow_fallback=False."""
    if not all(type(flag) is bool for flag in (writable, clone, allow_fallback)):
        raise StorageError("writable、clone 和 allow_fallback 必须为布尔值")
    if not clone and not allow_fallback:
        raise StorageError("未允许任何复制方式")
    _validate(manifest)
    destination = Path(destination)
    _disjoint(store, destination)
    copied = 0
    name = _component(destination.name)
    with _root(store) as objects, _root(destination.parent) as parent:
        os.mkdir(name, mode=0o700, dir_fd=parent)
        os.fsync(parent)
        with _descend(parent, [name]) as tree:
            for directory in manifest["directories"]:
                *parts, leaf = directory.split("/")
                with _descend(tree, parts) as fd:
                    os.mkdir(leaf, mode=0o700, dir_fd=fd)
            for entry in manifest["files"]:
                parts = entry["path"].split("/")[:-1]
                with _descend(tree, parts) as fd, _object(objects, entry) as source:
                    copied += _replicate(source, fd, entry, writable, clone, allow_fallback, originals)
            for directory in reversed(manifest["directories"]):
                with _descend(tree, directory.split("/")) as fd:
                    if not writable:
                        os.fchmod(fd, 0o500)
                    os.fsync(fd)
            if not writable:
                os.fchmod(tree, 0o500)
            os.fsync(tree)
    return copied
