"""Read-only scans for the passive Web monitor, separate from the managed object store."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from .catalog import Problem
from .scan_limits import Budget, Counter, Exhausted, ScanLimits
from .scan_work import meter_roots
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
            if item["complete"]
            and any(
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
    def __init__(self, home: Path, *, limits=None):
        self.limits = limits or ScanLimits.configured()
        self.cancel_event = threading.Event()
        self.home = home
        self.cache: dict[str, Reading] = {}
        self.boundaries = {}
        self.active = set()

    def scan(self, *, dirty=None, progress=None, cancel=None):
        from .associations import associate
        from .discovery import discover

        started = time.monotonic()
        cancel = cancel or self.cancel_event
        budget = Budget(self.limits, cancel)
        discovery = Counter(budget)
        discovery.max_entries = self.limits.discovery_entries
        discovery.check()
        if progress:
            progress(0, 0, "识别本地工程与数据目录")
        try:
            inventory = discover(self.home, guard=discovery)
            discovery.finish()
            projects = inventory["projects"]
            links = Counter(budget)
            links.max_entries = self.limits.association_entries
            associations = associate(self.home, projects, guard=links)
            if sum(len(row["owners"]) for row in associations["roots"]) > self.limits.claims:
                raise Exhausted("归属关联数量超限")
            aliases = set()
            rows, refs = normalize(projects, associations["roots"], self.home, links, aliases)
            cuts = partitions(rows)
            links.finish()
        except Exhausted as exc:
            # Without ownership boundaries no project total can be verified.
            raise Problem("unavailable", str(exc), 409) from None
        warnings = list(inventory["warnings"]) + list(associations["warnings"])
        full = dirty is None or not self.cache
        changed = set(rows) if full else set()
        if not full:
            for name in dirty:
                changed.update(overlapping(name, rows))
            for path in rows:
                if (
                    path not in self.cache
                    or cuts[path] != self.boundaries.get(path)
                    or self.cache[path].problems
                    or self.cache[path].links
                ):
                    changed.add(path)
        for row in rows.values():
            if row["kind"] != "project":
                continue
            path = Path(row["path"])
            if not path.is_relative_to(self.home) or ".." in path.parts or path == self.home:
                raise ValueError("无效的项目边界")

        def tick(count, label):
            if progress:
                progress(count, len(changed), label)

        tick(0, "读取目录元数据")
        reader = measure
        readings, _ = meter_roots(rows, changed, cuts, reader, budget, self.cache, tick)
        if cancel.is_set():
            raise InterruptedError
        incomplete = associations.get("incomplete", ())
        for path, row in rows.items():
            if row["project_id"] in incomplete:
                readings[path].problems.add("项目关联目录待核实")
        hardlinks = allocation(rows, readings)
        summaries, other = aggregate(projects, rows, refs, hardlinks)
        self.cache = readings
        self.boundaries = cuts
        self.active = set(rows)
        return {
            "projects": summaries,
            "aliases": sorted(aliases),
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
