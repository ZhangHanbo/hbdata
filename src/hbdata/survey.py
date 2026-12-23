"""Read-only scans for the passive Web monitor, separate from the managed object store."""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from .usage import Reading, allocation, measure, normalize, partitions


def aggregate(projects, rows, references, hardlinks):
    index = {
        p["id"]: {**p, "roots": [], "complete": True, "code_bytes": 0, "external_bytes": 0}
        for p in projects
    }
    other = []
    if hardlinks:
        other.append(hardlinks)
    for row in rows.values():
        pid = row["project_id"]
        if pid:
            project = index[pid]
            project["roots"].append(row)
            project["complete"] &= row["complete"]
            key = "code_bytes" if row["kind"] == "project" else "external_bytes"
            project[key] += row["bytes"] or 0
        else:
            other.append(row)
        for related in row["owners"]:
            if related != pid and related in index:
                index[related]["roots"].append(
                    {**row, "kind": "reference", "basis": "单独计量，未重复计入 · " + row["basis"]}
                )
    for row in references:
        offline = row["kind"] == "offline"
        for related in row["owners"]:
            if related in index:
                p = index[related]
                p["complete"] &= not offline
                p["roots"].append(
                    {
                        **row,
                        "complete": not offline,
                        "files": 0,
                        "bytes": None,
                        "issue": "路径暂不可核实" if offline else None,
                    }
                )
    for item in index.values():
        item["used_bytes"] = (
            item["code_bytes"] + item["external_bytes"]
            if any(
                r["kind"] in ("project", "external") and r["bytes"] is not None for r in item["roots"]
            )
            else None
        )
        item["roots"].sort(key=lambda r: (r["kind"] != "project", -(r["bytes"] or 0), r["path"]))
    return list(index.values()), sorted(other, key=lambda r: -(r["bytes"] or 0))


def overlapping(path, roots):
    """An event within an existing root normally needs just the innermost root."""
    item = Path(path)
    for ancestor in (item, *item.parents):
        if str(ancestor) in roots:
            return {str(ancestor)}
    prefix = str(item) + "/"
    return {p for p in roots if p.startswith(prefix)}


class Survey:
    def __init__(self, home: Path):
        self.home = home
        self.cache: dict[str, Reading] = {}
        self.boundaries = {}
        self.active = set()
        self.changed_paths = None
        self.index = None
        self.optimized = False

    def scan(self, *, dirty=None, progress=None, cancel=None):
        from .associations import associate
        from .discovery import discover

        started = time.monotonic()
        if self.index is not None:
            dirty = self.changed_paths
        cancel = cancel or threading.Event()
        if progress:
            progress(0, 0, "识别本地工程与数据目录")
        inventory = discover(self.home)
        projects = inventory["projects"]
        associations = associate(self.home, projects)
        rows, refs = normalize(projects, associations["roots"], self.home)
        cuts = partitions(rows)
        warnings = list(inventory["warnings"]) + list(associations["warnings"])
        full = dirty is None or not self.cache
        changed = set(rows) if full else set()
        if not full:
            # Avoid a paths x roots traversal when a large directory is rebuilt.
            # Case and Unicode normalisation can differ between events and APFS.
            from unicodedata import normalize as unicode_normalize

            def key(value):
                return unicode_normalize("NFD", str(value)).casefold()

            roots = {key(p): p for p in rows}
            if len(roots) != len(rows):
                changed.update(rows)
            events = {key(name) for name in dirty}
            for name in events:
                here = name
                while here and here != "/":
                    if here in roots:
                        changed.add(roots[here])
                        break
                    here = os.path.dirname(here)
            for path in rows:
                if any(key(parent) in events for parent in Path(path).parents):
                    changed.add(path)
            for path in rows:
                if (
                    path not in self.cache
                    or cuts[path] != self.boundaries.get(path)
                    or self.cache[path].problems
                    or self.cache[path].links
                    or not self.cache[path].present
                    or (
                        self.index is not None
                        and self.index.owners.get(path)
                        != (rows[path]["project_id"] or rows[path]["kind"])
                    )
                ):
                    changed.add(path)
        for row in rows.values():
            if row["kind"] != "project":
                continue
            path = Path(row["path"])
            if not path.is_relative_to(self.home) or ".." in path.parts or path == self.home:
                raise ValueError("无效的项目边界")
        self.rechecked = changed
        readings = {p: self.cache[p] for p in rows if p not in changed}

        def tick(count, label):
            if progress:
                progress(count, len(changed), label)

        tick(0, "读取目录元数据")
        reader = measure
        workers = 2
        if self.optimized:
            from .native import available, measure_fast

            if available():
                reader = measure_fast
                workers = min(4, os.cpu_count() or 1)
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="hbdata-usage") as pool:
            tasks = {
                pool.submit(reader, Path(path), cuts[path], cancel): path for path in sorted(changed)
            }
            for i, task in enumerate(as_completed(tasks), start=1):
                if cancel.is_set():
                    raise InterruptedError
                path = tasks[task]
                readings[path] = task.result()
                if self.optimized and readings[path].problems & {
                    "扫描期间发生变动",
                    "扫描期间目录已被替换",
                    "扫描期间根目录已被替换",
                }:
                    readings[path] = reader(Path(path), cuts[path], cancel)
                tick(i, rows[path]["label"])
            # A second name for a previously private file may emit only the
            # destination event. Its former single-link owner has no inode index.
            if not full and len(changed) < len(rows):
                known = {(r.device, i) for r in self.cache.values() for i in r.links}
                unknown_devices = {
                    readings[p].device
                    for p in changed
                    for i in readings[p].links
                    if (readings[p].device, i) not in known
                }
                verify = {p for p in rows.keys() - changed if readings[p].device in unknown_devices}
                if verify:
                    if self.index is not None:
                        self.index.reason = "新增硬链接，已核查同卷的潜在归属"
                    changed.update(verify)
                    extra = {pool.submit(reader, Path(p), cuts[p], cancel): p for p in sorted(verify)}
                    for task in as_completed(extra):
                        readings[extra[task]] = task.result()
        if cancel.is_set():
            raise InterruptedError
        conflict = False
        if self.index is not None:
            conflict = self.index.reconcile(rows, readings, cuts)
        hardlinks = allocation(rows, readings)
        if conflict:
            if hardlinks is None:
                hardlinks = {
                    "kind": "shared",
                    "label": "跨项目硬链接",
                    "path": "（多个目录）",
                    "owners": [],
                    "project_id": None,
                    "basis": "同卷硬链接需核实",
                    "files": 0,
                }
            hardlinks.update(complete=False, bytes=None, issue="共享文件的归属尚未核实")
        summaries, other = aggregate(projects, rows, refs, hardlinks)
        self.cache = readings
        self.boundaries = cuts
        self.active = set(rows)
        return {
            "projects": summaries,
            "other": other,
            "warnings": list(dict.fromkeys(warnings)),
            "scopes": inventory["scopes"],
            "excluded": inventory["excluded"],
            "duration_seconds": round(time.monotonic() - started, 2),
            "sample_type": "full" if full else "incremental",
            "roots_read": len(changed),
            "measured_projects": sorted(
                {rows[path]["project_id"] for path in changed if rows[path]["project_id"]}
            ),
        }
