"""Restartable directory readings. No index entry grants permission to traverse a path."""

from __future__ import annotations

import json
import os
import sys
from collections import defaultdict
from pathlib import Path

from .catalog import check, encode
from .usage import Reading

VERSION = 1

SCHEMA = """
CREATE TABLE IF NOT EXISTS hb_roots(
    path TEXT PRIMARY KEY, body TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hb_valid(
    project TEXT PRIMARY KEY, body TEXT NOT NULL, verified REAL NOT NULL,
    level TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hb_requests(
    request TEXT PRIMARY KEY, sample INTEGER NOT NULL
) WITHOUT ROWID;
"""


def _as_reading(data):
    return Reading(
        allocated=data["allocated"],
        files=data["files"],
        device=data["device"],
        links={int(key): value for key, value in data["links"].items()},
        problems=set(data["problems"]),
        present=data["present"],
    )


def _dump(reading, cuts, owner):
    return encode(
        {
            "allocated": reading.allocated,
            "files": reading.files,
            "device": reading.device,
            "links": reading.links,
            "problems": sorted(reading.problems),
            "present": reading.present,
            "cuts": sorted(cuts),
            "owner": owner,
        }
    )


class ScanIndex:
    """Load the last committed generation, publish diffs in History.record's transaction."""

    def __init__(self, db, home: Path):
        self.sample = db.execute("SELECT coalesce(max(id),0) FROM samples").fetchone()[0]
        self.identity = [VERSION, sys.platform, str(home), home.stat().st_dev, home.stat().st_ino]
        self.before = dict(db.execute("SELECT path,body FROM hb_roots"))
        self.after = {}
        self.checkpoint = {}
        self.retry = set()
        self.cache = {}
        self.cuts = {}
        self.owners = {}
        self.reason = None
        self.valid = False
        meta = db.execute("SELECT body FROM state WHERE key='incremental'").fetchone()
        if meta:
            try:
                data = json.loads(meta[0])
                if data["identity"] == self.identity and data["sample"] == self.sample:
                    for path, body in self.before.items():
                        row = json.loads(body)
                        self.cache[path] = _as_reading(row)
                        self.cuts[path] = set(row["cuts"])
                        self.owners[path] = row["owner"]
                    if not isinstance(data["retry"], list) or not all(
                        isinstance(x, str) for x in data["retry"]
                    ):
                        raise ValueError("Invalid retry roots")
                    if not isinstance(data["checkpoint"], dict):
                        raise ValueError("Invalid journal checkpoint")
                    self.retry = set(data["retry"])
                    self.checkpoint = data["checkpoint"]
                    self.valid = True
            except (ValueError, KeyError, AttributeError, TypeError):
                self.cache.clear()
                self.cuts.clear()
                self.owners.clear()
        if not self.valid:
            self.reason = "索引初建" if not self.sample else "索引失效或版本已变化"

    def prepare(self, survey, marker):
        from .journal import collect

        forced = os.getenv("HBDATA_FORCE_FULL") == "1"
        self.checkpoint, dirty, reason = collect(survey.home, {} if forced else self.checkpoint, marker)
        if not self.valid or forced:
            dirty = None
        self.reason = "手动全量核查" if forced else self.reason or reason
        if dirty is not None:
            dirty.update(self.retry)
        survey.cache = dict(self.cache)
        survey.boundaries = self.cuts
        survey.index = self
        survey.changed_paths = dirty
        survey.optimized = True

    def reconcile(self, rows, readings, cuts):
        """An unreadable peer must not silently turn a shared file into a private one."""
        retry = {path for path, r in readings.items() if not r.present or r.problems}
        missing = self.cache.keys() - readings.keys()
        links = defaultdict(set)
        owners = {p: r["project_id"] or r["kind"] for p, r in rows.items()}
        for collection in (self.cache, readings):
            for path, value in collection.items():
                for inode in value.links:
                    links[value.device, inode].add(path)
        uncertain = set()
        moved = defaultdict(set)
        for path in readings.keys() - self.cache.keys():
            moved[owners[path]].add(path)
        for (dev, ino), peers in links.items():
            if len(peers) < 2:
                continue
            sizes = {
                readings[p].links[ino]
                for p in peers
                if p in readings and readings[p].device == dev and ino in readings[p].links
            }
            # Missing roots are retained until their previously shared files
            # are either observed again or known to be unlinked.
            affected = peers & (retry | missing)
            # A directory can move without changing the project identity. A freshly
            # measured link under that same owner supersedes the orphaned path.
            for prior in tuple(affected & missing):
                if any(
                    candidate not in retry
                    and readings[candidate].device == dev
                    and ino in readings[candidate].links
                    for candidate in moved.get(self.owners[prior], ())
                ):
                    affected.discard(prior)
            if affected and not sizes and not (peers & retry):
                continue
            if affected or len(sizes) > 1:
                uncertain.update(peers)
        for path in uncertain & readings.keys():
            readings[path].problems.add("共享文件的归属尚未核实")
        retry.update(uncertain)
        self.retry = retry
        self.after = {
            path: (
                self.before[path]
                if path in retry and path in self.before and self.valid
                else _dump(value, cuts[path], owners[path])
            )
            for path, value in readings.items()
        }
        for path in missing & uncertain:
            self.after[path] = self.before[path]
        return bool(uncertain)

    def commit(self, db, sample):
        check(sample == self.sample + 1, "索引版本已变化，需重新刷新", "conflict", 409)
        db.executemany(
            "DELETE FROM hb_roots WHERE path=?", ((p,) for p in self.before.keys() - self.after.keys())
        )
        db.executemany(
            "INSERT INTO hb_roots VALUES(?,?) ON CONFLICT(path) DO UPDATE SET body=excluded.body",
            ((p, body) for p, body in self.after.items() if body != self.before.get(p)),
        )
        state = encode(
            {
                "identity": self.identity,
                "sample": sample,
                "retry": sorted(self.retry),
                "checkpoint": self.checkpoint,
            }
        )
        db.execute(
            "INSERT INTO state VALUES('incremental',?) ON CONFLICT(key) DO UPDATE SET body=excluded.body",
            (state,),
        )
