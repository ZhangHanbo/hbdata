"""Append-only passive measurements. No HBData managed-store configuration is used."""

from __future__ import annotations

import json
import math
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from .catalog import MAX_BYTES, GiB, Problem, check, encode, sha
from .scan_index import SCHEMA as INDEX_SCHEMA

DAY = 86400
SCHEMA = (
    """
PRAGMA journal_mode=PERSIST;
PRAGMA synchronous=FULL;
PRAGMA trusted_schema=OFF;
PRAGMA temp_store=MEMORY;
CREATE TABLE IF NOT EXISTS samples(
 id INTEGER PRIMARY KEY, observed REAL NOT NULL, mode TEXT NOT NULL, free INTEGER NOT NULL,
 project_count INTEGER NOT NULL, metadata TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS projects(
 id TEXT PRIMARY KEY, body TEXT NOT NULL, last_sample INTEGER NOT NULL,
 baseline INTEGER, initial_limit INTEGER, custom_limit INTEGER, last_complete REAL);
CREATE TABLE IF NOT EXISTS points(
 project TEXT NOT NULL, sample INTEGER NOT NULL, used INTEGER, scope TEXT NOT NULL,
 PRIMARY KEY(project,sample));
CREATE TABLE IF NOT EXISTS changes(
 id INTEGER PRIMARY KEY, project TEXT NOT NULL, at REAL NOT NULL,
 previous INTEGER, current INTEGER);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, body TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS sample_time ON samples(observed);
"""
    + INDEX_SCHEMA
)


def iso(when):
    if when is None:
        return None
    return datetime.fromtimestamp(when, timezone.utc).isoformat(timespec="seconds")


def suggested_limit(used):
    return used + (20 if used >= 5 * GiB else 5) * GiB


def _reclassified(path, data_roots):
    # A dependency previously mistaken for a project now belongs to a metered
    # data directory. Keep its history, without treating it as a missing repo.
    return any(path == root or path.startswith(root + "/") for root in data_roots)


def _level(used, limit):
    if used is None or not limit:
        return "unknown"
    return "over" if used >= limit else "warning" if 5 * used >= 4 * limit else "normal"


def signature(project):
    return sha(
        encode(
            sorted(
                ("root" if r["kind"] == "project" else r["path"], r["kind"])
                for r in project["roots"]
                if r["kind"] != "reference"
            )
        )
    )


def chart(samples, limit=160):
    # Keep extrema in each time bucket, including gaps. No interpolated data.
    if len(samples) <= limit:
        return samples
    step = math.ceil(len(samples) / (limit // 3 - 1))
    result = [samples[0]]
    for i in range(1, len(samples) - 1, step):
        batch = samples[i : min(i + step, len(samples) - 1)]
        valid = [v for v in batch if v[1] is not None]
        picked = []
        if valid:
            picked.extend([min(valid, key=lambda v: v[1]), max(valid, key=lambda v: v[1])])
        if len(valid) < len(batch):
            picked.append(next(v for v in batch if v[1] is None))
        result.extend(sorted(set(picked)))
    return result + [samples[-1]]


def trends(values, interval):
    """Return direct deltas only for comparable samples. Gaps break growth estimates."""
    if not values:
        return {"history": [], "delta_bytes": None, "delta_day_bytes": None, "forecast_days": None}
    recent = []
    end = values[-1][0]
    for stamp, amount, scope in reversed(values):
        if (
            scope != values[-1][2]
            or amount is None
            or (recent and (recent[-1][0] - stamp > max(3600, interval * 3) or stamp >= recent[-1][0]))
        ):
            break
        if stamp < end - 7 * DAY:
            break
        recent.append((stamp, amount))
    delta = recent[0][1] - recent[1][1] if len(recent) > 1 else None
    daily = rate = None
    if recent and end - recent[-1][0] >= DAY:
        base = min(recent, key=lambda t: abs(t[0] - end + DAY))
        if abs(base[0] - end + DAY) <= max(1800, interval * 2):
            daily = recent[0][1] - base[1]
        rate = (recent[0][1] - recent[-1][1]) * DAY / (end - recent[-1][0])
    points = []
    prior = None
    for stamp, amount, scope in values:
        if prior and (scope != prior[2] or stamp - prior[0] > max(3600, interval * 3)):
            points.append(((stamp + prior[0]) / 2, None))
        points.append((stamp, amount))
        prior = (stamp, amount, scope)
    return {
        "history": [{"at": iso(s), "bytes": b} for s, b in chart(points)],
        "delta_bytes": delta,
        "delta_day_bytes": daily,
        "daily_rate": rate,
    }


class History:
    def __init__(self, folder: Path, *, readonly=False):
        self.lock = threading.RLock()
        self.path = folder / "observations.sqlite"
        for path in (self.path, folder / "observations.sqlite-journal"):
            check(
                not path.is_symlink()
                and (not path.exists() or path.is_file() and path.stat().st_nlink == 1),
                "监控记录目录不安全",
            )
        self.cached = None
        if readonly:
            if not self.path.exists():
                self.db = sqlite3.connect(":memory:")
                self.db.executescript(SCHEMA)
            else:
                self.db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True)
            self.db.row_factory = sqlite3.Row
            self.db.executescript("PRAGMA trusted_schema=OFF; PRAGMA query_only=ON; BEGIN;")
            return
        self.db = sqlite3.connect(self.path, check_same_thread=False)
        os.chmod(self.path, 0o600)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(SCHEMA)
        if self.db.execute("PRAGMA user_version").fetchone()[0] == 0:
            self.db.execute("PRAGMA user_version=1")
        journal = folder / "observations.sqlite-journal"
        if journal.exists():
            os.chmod(journal, 0o600)

    def close(self):
        with self.lock:
            self.db.close()

    def record(self, report, free_bytes, observed=None, *, index=None):
        with self.lock, self.db:
            self.db.execute("BEGIN IMMEDIATE")
            stamp = time.time() if observed is None else observed
            prior = self.db.execute("SELECT MAX(observed) FROM samples").fetchone()[0]
            check(prior is None or stamp > prior, "采样时钟未向前，保留已有记录", "clock", 409)
            current = report["projects"]
            previous = {p["id"]: p for p in self.db.execute("SELECT * FROM projects")}
            check(current or not previous, "未找到上次的工程，保留原有快照", "unavailable", 409)
            check(len({p["id"] for p in current}) == len(current), "重复项目标识，已暂停本轮")
            measured = set(report.get("measured_projects", ()))
            meta = {
                k: v
                for k, v in report.items()
                if k not in ("projects", "other", "observed", "measured_projects")
            }
            meta["data_roots"] = sorted(
                {
                    row["path"]
                    for group in (report["other"], *(p["roots"] for p in current))
                    for row in group
                    if row["kind"] in {"shared", "unassigned", "external"}
                    and row["complete"]
                    and row["path"].startswith("/")
                }
            )
            sample = self.db.execute(
                "INSERT INTO samples(observed,mode,free,project_count,metadata) VALUES(?,?,?,?,?)",
                (stamp, meta["sample_type"], free_bytes, len(current), encode(meta)),
            ).lastrowid
            if index is not None:
                index.commit(self.db, sample)
                self.db.execute("INSERT INTO hb_requests VALUES(?,?)", (meta["batch_id"], sample))
            seen = set()
            good = 0
            current_paths = {r["path"] for p in current for r in p["roots"] if r["kind"] != "reference"}
            current_paths.update(r["path"] for r in report["other"])
            for info in current:
                pid = info["id"]
                seen.add(pid)
                prev = previous.get(pid)
                if prev:
                    old = json.loads(prev["body"])
                    # An external root disappearing must not look like savings.
                    for r in old["roots"]:
                        if r["kind"] in ("external", "offline") and r["path"] not in current_paths:
                            info["roots"].append(
                                {
                                    **r,
                                    "kind": "offline",
                                    "bytes": None,
                                    "files": 0,
                                    "complete": False,
                                    "issue": "上次登记的数据目录当前不可见",
                                }
                            )
                            info["complete"] = False
                body = encode(info)
                if info["complete"] and info["used_bytes"] is not None:
                    good += 1
                    limit = (prev["custom_limit"] or prev["initial_limit"]) if prev else None
                    level = _level(info["used_bytes"], limit or suggested_limit(info["used_bytes"]))
                    self.db.execute(
                        """INSERT INTO hb_valid VALUES(?,?,?,?) ON CONFLICT(project)
                                DO UPDATE SET body=excluded.body,verified=excluded.verified,
                                level=excluded.level WHERE hb_valid.body!=excluded.body
                                OR hb_valid.level!=excluded.level""",
                        (pid, body, stamp, level),
                    )
                # A cached directory must not become a new observation when a different project writes.
                if (
                    meta["sample_type"] == "incremental"
                    and pid not in measured
                    and prev
                    and prev["last_sample"] == sample - 1
                    and body == prev["body"]
                ):
                    self.db.execute(
                        "UPDATE projects SET last_sample=?,last_complete=COALESCE(?,last_complete) WHERE id=?",
                        (sample, stamp if info["complete"] else None, pid),
                    )
                    continue
                value = info["used_bytes"] if info["complete"] else None
                initial = suggested_limit(value) if value is not None else None
                self.db.execute(
                    """INSERT INTO projects(id,body,last_sample,baseline,initial_limit,last_complete)
                VALUES(?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET
                body=excluded.body,last_sample=excluded.last_sample,
                baseline=COALESCE(projects.baseline,excluded.baseline),
                initial_limit=COALESCE(projects.initial_limit,excluded.initial_limit),
                last_complete=COALESCE(excluded.last_complete,projects.last_complete)""",
                    (pid, body, sample, value, initial, stamp if value is not None else None),
                )
                self.db.execute(
                    "INSERT INTO points VALUES(?,?,?,?)", (pid, sample, value, signature(info))
                )
            if index is not None:
                check(good or not previous, "所有项目均无法核实，保留上次结果", "unavailable", 409)
            for pid in previous.keys() - seen:
                if previous[pid]["last_sample"] < sample - 1 and _reclassified(
                    json.loads(previous[pid]["body"])["path"], meta["data_roots"]
                ):
                    continue
                if previous[pid]["last_sample"] == sample - 1 or meta["sample_type"] == "full":
                    self.db.execute("INSERT INTO points VALUES(?,?,NULL,'missing')", (pid, sample))
            self.db.execute(
                """INSERT INTO state VALUES('other',?) ON CONFLICT(key)
                                DO UPDATE SET body=excluded.body""",
                (encode(report["other"]),),
            )
            self.cached = None

    def budget(self, project_id, limit_bytes):
        check(
            isinstance(project_id, str)
            and (limit_bytes is None or type(limit_bytes) is int and 0 < limit_bytes <= MAX_BYTES),
            "请输入有效的项目与正整数额度",
        )
        with self.lock, self.db:
            rec = self.db.execute(
                "SELECT custom_limit FROM projects WHERE id=?", (project_id,)
            ).fetchone()
            if rec is None:
                raise Problem("not_found", "没有找到这个项目", 404)
            self.db.execute("UPDATE projects SET custom_limit=? WHERE id=?", (limit_bytes, project_id))
            self.db.execute(
                "INSERT INTO changes(project,at,previous,current) VALUES(?,?,?,?)",
                (project_id, time.time(), rec[0], limit_bytes),
            )
            self.cached = None

    def snapshot(self, interval):
        with self.lock:
            if self.cached is not None:
                return self.cached
            last = self.db.execute("SELECT * FROM samples ORDER BY id DESC LIMIT 1").fetchone()
            if last is None:
                return {
                    "projects": [],
                    "other": [],
                    "warnings": [],
                    "scopes": [],
                    "excluded": [],
                    "sample_count": 0,
                    "batch_id": "empty",
                    "verified_count": 0,
                    "pending_count": 0,
                    "last_success": None,
                    "fallback_reason": None,
                    "last_scan": None,
                    "last_full_scan": None,
                    "duration_seconds": None,
                    "shared_bytes": 0,
                    "unassigned_bytes": 0,
                    "volume_history": [],
                    "sample_type": "full",
                }
            start = last["observed"] - 30 * DAY
            first_id = self.db.execute(
                "SELECT MIN(id) FROM samples WHERE observed>=?", (start,)
            ).fetchone()[0]
            all_projects = []
            result = json.loads(last["metadata"])
            data_roots = result.pop("data_roots", ())
            valid_table = self.db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='hb_valid'"
            ).fetchone()
            measured = set(result.pop("read_ids", ()))
            result.setdefault("batch_id", f"legacy-{last['id']}")
            result.setdefault("fallback_reason", None)
            last_success = result.pop("last_success", None)
            observed = {
                r["id"]: r["observed"]
                for r in self.db.execute(
                    "SELECT id,observed FROM samples WHERE id IN (SELECT DISTINCT last_sample FROM projects)"
                )
            }
            for rec in self.db.execute("SELECT * FROM projects"):
                pid = rec["id"]
                item = json.loads(rec["body"])
                if rec["last_sample"] != last["id"] and _reclassified(item["path"], data_roots):
                    continue
                last_seen = observed[rec["last_sample"]]
                if rec["last_sample"] != last["id"]:
                    item.update(complete=False, used_bytes=None, code_bytes=0, external_bytes=0)
                    for r in item["roots"]:
                        r.update(bytes=None, complete=False, files=0, issue="本次未发现该项目")
                    result["warnings"].append(item["name"] + " 本次不可见，已保留历史记录。")
                limit = rec["custom_limit"] or rec["initial_limit"]
                usage = item["used_bytes"]
                # Stream the chart window one project at a time; long histories need not fit in RAM.
                values = [
                    tuple(r)
                    for r in self.db.execute(
                        """SELECT s.observed,p.used,p.scope
                            FROM points p JOIN samples s ON s.id=p.sample
                            WHERE p.project=? AND p.sample>=? ORDER BY p.sample""",
                        (pid, first_id),
                    )
                ]
                trend = trends(values, interval)
                rate = trend.pop("daily_rate", None)
                level = "unknown"
                forecast = None
                if item["complete"] and limit and usage is not None:
                    level = (
                        "over" if usage >= limit else "warning" if 5 * usage >= 4 * limit else "normal"
                    )
                    if rate and rate > 0 and usage < limit:
                        forecast = math.ceil((limit - usage) / rate)
                trend["forecast_days"] = forecast
                valid = bool(item["complete"] and usage is not None)
                last_amount = usage if valid else None
                verified = last_seen if valid else rec["last_complete"]
                last_level = level
                issue = None
                if not valid:
                    # A stale value is labelled separately. It never enters the current sum.
                    item.update(complete=False, used_bytes=None)
                    trend.update(delta_bytes=None, delta_day_bytes=None, forecast_days=None)
                    issue = next((r["issue"] for r in item["roots"] if r.get("issue")), "本轮未能核实")
                    saved = (
                        self.db.execute("SELECT * FROM hb_valid WHERE project=?", (pid,)).fetchone()
                        if valid_table
                        else None
                    )
                    legacy = self.db.execute(
                        """SELECT used FROM points WHERE project=? AND used IS NOT NULL
                                              ORDER BY sample DESC LIMIT 1""",
                        (pid,),
                    ).fetchone()
                    if legacy:
                        last_amount = legacy[0]
                    if saved and last_amount == json.loads(saved["body"])["used_bytes"]:
                        last_level = saved["level"]
                if verified is not None:
                    last_success = max(last_success or 0, verified)
                all_projects.append(
                    {
                        **item,
                        **trend,
                        "id": pid,
                        "level": level,
                        "baseline_bytes": rec["baseline"],
                        "limit_bytes": limit,
                        "budget_source": "custom"
                        if rec["custom_limit"]
                        else "default"
                        if limit
                        else "pending",
                        "last_seen": iso(last_seen),
                        "last_complete": iso(rec["last_complete"]),
                        "verification": (
                            "pending"
                            if not valid
                            else "measured"
                            if (pid in measured or last["mode"] == "full")
                            else "unchanged"
                        ),
                        "verified_at": iso(verified),
                        "last_valid_bytes": last_amount,
                        "last_valid_level": last_level,
                        "pending_reason": issue,
                    }
                )
            other = json.loads(
                self.db.execute("SELECT body FROM state WHERE key='other'").fetchone()[0]
            )
            for root in other:
                if not root["complete"]:
                    root["bytes"] = None
            full = self.db.execute("SELECT MAX(observed) FROM samples WHERE mode='full'").fetchone()[0]
            volume = self.db.execute(
                "SELECT observed,free FROM samples WHERE observed>=? ORDER BY id", (start,)
            )
            self.cached = {
                **result,
                "last_scan": iso(last["observed"]),
                "last_success": iso(last_success),
                "verified_count": sum(p["complete"] for p in all_projects),
                "pending_count": sum(not p["complete"] for p in all_projects),
                "last_full_scan": iso(full),
                "sample_count": self.db.execute("SELECT COUNT(*) FROM samples").fetchone()[0],
                "projects": sorted(all_projects, key=lambda p: -(p["used_bytes"] or 0)),
                "other": other,
                "volume_history": [
                    {"at": iso(s), "bytes": b} for s, b in chart([tuple(v) for v in volume])
                ],
                "shared_bytes": sum(r["bytes"] or 0 for r in other if r["kind"] == "shared"),
                "unassigned_bytes": sum(r["bytes"] or 0 for r in other if r["kind"] == "unassigned"),
            }
            return self.cached
