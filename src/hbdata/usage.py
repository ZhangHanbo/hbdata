"""Metadata-only physical-allocation estimates for disjoint local roots."""

from __future__ import annotations

import errno
import os
import stat
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .scan_limits import Counter

DATALESS = 0x40000000
DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


@dataclass
class Reading:
    allocated: int = 0
    files: int = 0
    device: int = 0
    links: dict[int, int] = field(default_factory=dict)
    problems: set[str] = field(default_factory=set)
    present: bool = False
    # Transient, used only to detect a hard link created during this very pass.
    link_change_ns: int = field(default=0, compare=False, repr=False)

    def error(self, exc):
        if exc.errno in {errno.EACCES, errno.EPERM}:
            self.problems.add("权限不足")
        elif exc.errno in {errno.ENOENT, errno.ESTALE}:
            self.problems.add("扫描期间发生变动" if self.present else "目录不可达")
        elif exc.errno in {errno.ELOOP, errno.ENOTDIR}:
            self.problems.add("路径含链接或已被替换")
        else:
            self.problems.add("无法完整读取元数据")


def open_dir(path: Path):
    """Never resolve a link, including in an intermediate component."""
    if not path.is_absolute() or ".." in path.parts or path.anchor != "/":
        raise OSError(errno.EINVAL, "unsafe directory")
    fd = os.open("/", DIRECTORY)
    try:
        for component in path.parts[1:]:
            new = os.open(component, DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = new
        return fd
    except BaseException:
        os.close(fd)
        raise


def directory_id(path):
    """Identify the opened directory, keeping case-sensitive names distinct."""
    fd = open_dir(Path(path))
    try:
        info = os.fstat(fd)
        return info.st_dev, info.st_ino
    finally:
        os.close(fd)


def child_ids(children):
    return {directory_id(path) for path in children}


def measure(path: Path, children: set[str], cancel=None) -> Reading:
    """Stat only, never read file contents. Count allocated 512-byte blocks, including directory metadata."""
    result = Reading()
    guard = cancel if isinstance(cancel, Counter) else None

    def walk(fd, folder, depth):
        if depth > 256:
            result.problems.add("目录深度过大")
            return
        if cancel and cancel.is_set():
            raise InterruptedError
        try:
            with os.scandir(fd) as entries:
                for entry in entries:
                    if cancel and cancel.is_set():
                        raise InterruptedError
                    if guard:
                        guard.step()
                    try:
                        info = entry.stat(follow_symlinks=False)
                        if info.st_dev != result.device:
                            result.problems.add("已跳过其他卷")
                            continue
                        if stat.S_ISDIR(info.st_mode):
                            child = folder + "/" + entry.name
                            if child in children or (info.st_dev, info.st_ino) in excluded:
                                continue
                            if getattr(info, "st_flags", 0) & DATALESS:
                                result.problems.add("已跳过未下载目录")
                                continue
                            sub = os.open(entry.name, DIRECTORY, dir_fd=fd)
                            try:
                                opened = os.fstat(sub)
                                if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
                                    result.problems.add("扫描期间目录已被替换")
                                else:
                                    result.allocated += opened.st_blocks * 512
                                    walk(sub, child, depth + 1)
                            finally:
                                os.close(sub)
                        elif stat.S_ISREG(info.st_mode):
                            result.files += 1
                            if info.st_nlink > 1:
                                if guard:
                                    guard.step(0, links=1)
                                result.link_change_ns = max(result.link_change_ns, info.st_ctime_ns)
                                size = info.st_blocks * 512
                                if result.links.setdefault(info.st_ino, size) != size:
                                    result.problems.add("扫描期间发生变动")
                            else:
                                result.allocated += info.st_blocks * 512
                        else:
                            # Link metadata only. Never traverse its target.
                            result.allocated += info.st_blocks * 512
                    except InterruptedError:
                        raise
                    except OSError as exc:
                        result.error(exc)
        except InterruptedError:
            raise
        except OSError as exc:
            result.error(exc)

    try:
        excluded = child_ids(children)
        fd = open_dir(path)
        try:
            start = os.fstat(fd)
            result.present = True
            result.device = start.st_dev
            result.allocated = start.st_blocks * 512
            if getattr(start, "st_flags", 0) & DATALESS:
                result.problems.add("未下载的目录")
            else:
                walk(fd, str(path), 0)
            if os.fstat(fd).st_mtime_ns != start.st_mtime_ns:
                result.problems.add("扫描期间发生变动")
            after = path.lstat()
            if (start.st_dev, start.st_ino) != (after.st_dev, after.st_ino):
                result.problems.add("扫描期间根目录已被替换")
        finally:
            os.close(fd)
    except InterruptedError:
        raise
    except OSError as exc:
        result.error(exc)
    return result


def normalize(projects, associations, home, guard=None, aliases=None):
    """Disjoint roots. Ownership conflicts are never silently charged to a project."""
    rows = {}
    references = []
    ids = {p["id"] for p in projects}
    identities = {}

    def canonical(path):
        if guard:
            guard.step()
        try:
            return identities.setdefault(directory_id(path), path)
        except OSError:
            # An unavailable path must remain visible as pending in measure().
            return path

    for p in projects:
        canonical(p["path"])
        rows[p["path"]] = {
            "path": p["path"],
            "label": p["name"],
            "basis": p["basis"],
            "project_id": p["id"],
            "owners": [p["id"]],
            "kind": "project",
        }
    for original in associations:
        row = dict(original)
        path = str(Path(row["path"]))
        row["path"] = path
        pid = row.get("project_id")
        owners = set(row.get("owners", [])) & ids
        if pid in ids:
            owners.add(pid)
        row.update(owners=sorted(owners), project_id=pid if pid in ids else None)
        if row["kind"] in {"offline", "reference"}:
            references.append(row)
            continue
        if row["kind"] == "external" and pid not in ids:
            row["kind"] = "unassigned"
        if row["kind"] != "external":
            row["project_id"] = None
        if not Path(path).is_relative_to(home) or ".." in Path(path).parts or Path(path) == home:
            references.append({**row, "kind": "offline", "basis": "超出已核实的本机用户目录"})
            continue
        actual = canonical(path)
        if actual != path and aliases is not None:
            aliases.add(path)
        path = row["path"] = actual
        if path in rows:
            existing = rows[path]
            existing["owners"] = sorted(owners | set(existing["owners"]))
            if existing["kind"] == "project":
                references.append(
                    {**row, "kind": "reference", "basis": "已作为独立工程计量 · " + row["basis"]}
                )
            elif row["project_id"] != existing["project_id"]:
                existing.update(project_id=None, kind="shared", basis="多个归属指向同一目录，单列一次")
            continue
        rows[path] = row
    return rows, references


def partitions(roots):
    """Each parent walk skips its nearest separately measured child directories."""
    cuts = {p: set() for p in roots}

    # Case folding is a lookup hint only. Never equate distinct Linux directories.
    def hint(value):
        return unicodedata.normalize("NFD", str(value)).casefold()

    candidates = {}
    for path in cuts:
        candidates.setdefault(hint(path), []).append(path)
    for child in cuts:
        for ancestor in Path(child).parents:
            parent = str(ancestor)
            if parent in cuts:
                cuts[parent].add(child)
                break
            same_spelling = candidates.get(hint(ancestor), ())
            if same_spelling:
                try:
                    identity = directory_id(ancestor)
                    match = next((p for p in same_spelling if directory_id(p) == identity), None)
                except OSError:
                    continue
                if match:
                    cuts[match].add(child)
                    break
    return cuts


def allocation(rows, readings):
    # When links straddle independent accounts, place their bytes in a shared bucket.
    # Keep a deterministic first location only within the same account.
    assigned = {}
    sizes = {}
    shared = 0
    shared_links = 0
    for path in sorted(rows):
        row = rows[path]
        sample = readings[path]
        sizes[path] = sample.allocated
        owner = row["project_id"] or row["kind"]
        for inode, length in sample.links.items():
            key = (sample.device, inode)
            if key not in assigned:
                assigned[key] = (owner, path, length)
                sizes[path] += length
            else:
                first, previous, amount = assigned[key]
                if first is not None and first != owner:
                    sizes[previous] -= amount
                    shared += amount
                    shared_links += 1
                    assigned[key] = (None, previous, amount)
    for path, row in rows.items():
        sample = readings[path]
        row.update(
            bytes=sizes[path] if sample.present and not sample.problems else None,
            complete=sample.present and not sample.problems,
            files=sample.files,
            issue="、".join(sorted(sample.problems)) or None,
        )
    if shared_links:
        return {
            "kind": "shared",
            "label": "跨项目硬链接",
            "path": "（多个目录）",
            "owners": [],
            "project_id": None,
            "basis": "相同设备与文件编号，跨归属的分配量单独计算一次",
            "files": shared_links,
            "bytes": shared,
            "complete": True,
            "issue": None,
        }
    return None
