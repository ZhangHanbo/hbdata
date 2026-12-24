"""Finite, per-host scan history. Called only inside a scan's write transaction."""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone

from .catalog import Problem

SCHEMA = """
CREATE TABLE IF NOT EXISTS hb_valid(
    project TEXT PRIMARY KEY, body TEXT NOT NULL, verified REAL NOT NULL,
    level TEXT NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hb_requests(
    request TEXT PRIMARY KEY, sample INTEGER NOT NULL
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hb_seen(
    project TEXT PRIMARY KEY, seen REAL NOT NULL, amount INTEGER
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS hb_retired(
    slot INTEGER PRIMARY KEY, bits INTEGER NOT NULL
);
"""


def iso(when):
    if when is None:
        return None
    return datetime.fromtimestamp(when, timezone.utc).isoformat(timespec="seconds")


def limit():
    value = os.getenv("HBDATA_HISTORY_ROUNDS", "100")
    if (
        not value.isascii()
        or not value.isdigit()
        or not 1 <= len(value) <= 4
        or not 1 <= int(value) <= 1000
    ):
        raise Problem("invalid", "历史保留轮数应在 1 至 1000 之间", 422)
    return int(value)


def exists(db, table):
    return bool(
        db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    )


def preview(db):
    n = limit()
    count, oldest, last = db.execute("SELECT count(*), min(observed), max(id) FROM samples").fetchone()
    evict = max(0, count + 1 - n)
    through = (
        db.execute(
            "SELECT observed FROM samples ORDER BY id DESC LIMIT 1 OFFSET ?", (n - 1,)
        ).fetchone()
        if evict
        else None
    )
    return {
        "sample_count": count,
        "latest_id": last or 0,
        "history_limit": n,
        "evict_next": evict,
        "oldest_at": iso(oldest),
        "evict_through": iso(through[0]) if through else None,
    }


def _positions(request):
    # Old clients have no expected generation. A bounded tombstone filter refuses a
    # possible late replay instead of silently appending another observation.
    digest = hashlib.sha256(request.encode()).digest()
    for i in range(0, 16, 4):
        value = int.from_bytes(digest[i : i + 4], "little")
        yield (value >> 8) % 16384, 1 << (value % 62)


def check_request(db, request, base_id):
    last = db.execute("SELECT COALESCE(max(id),0) FROM samples").fetchone()[0]
    if request and exists(db, "hb_requests"):
        row = db.execute("SELECT sample FROM hb_requests WHERE request=?", (request,)).fetchone()
        if row and row[0] == last:
            return True
        if row or (
            base_id is None
            and exists(db, "hb_retired")
            and all(
                db.execute("SELECT 1 FROM hb_retired WHERE slot=? AND (bits & ?) != 0", p).fetchone()
                for p in _positions(request)
            )
        ):
            raise Problem("stale", "该批次已结束，请读取最新快照", 409)
    if base_id is not None and base_id != last:
        raise Problem("stale", "批次已变化，请读取最新快照", 409)
    return False


def rotate(db):
    boundary = db.execute(
        "SELECT id FROM samples ORDER BY id DESC LIMIT 1 OFFSET ?", (limit(),)
    ).fetchone()
    if boundary is None:
        return
    db.execute("""INSERT INTO state(key,body)
        SELECT 'last_full',CAST(MAX(observed) AS TEXT) FROM samples WHERE mode='full'
        HAVING MAX(observed) IS NOT NULL
        ON CONFLICT(key) DO UPDATE SET body=excluded.body""")
    for (request,) in db.execute("SELECT request FROM hb_requests WHERE sample<=?", boundary):
        db.executemany(
            """INSERT INTO hb_retired VALUES(?,?) ON CONFLICT(slot)
          DO UPDATE SET bits=hb_retired.bits | excluded.bits""",
            _positions(request),
        )
    db.execute("DELETE FROM hb_requests WHERE sample<=?", boundary)
    db.execute("DELETE FROM points WHERE sample<=?", boundary)
    db.execute("DELETE FROM samples WHERE id<=?", boundary)
