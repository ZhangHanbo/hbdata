"""One-shot storage measurements. No watcher, scheduler or resident workers."""

from __future__ import annotations

import fcntl
import os
import re
import secrets
import shutil
from contextlib import closing
from pathlib import Path

from .catalog import GiB, Problem
from .history import History
from .monitor_session import private_file
from .survey import Survey


class Observer:
    def __init__(self, home: Path, folder: Path):
        self.home = home
        self.folder = folder

    def request_scan(self, *, snapshot=False, request_id=None):
        from .scan_index import ScanIndex

        if request_id is not None and (
            not isinstance(request_id, str)
            or not re.fullmatch(
                r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", request_id
            )
        ):
            raise Problem("invalid", "请求编号无效", 422)
        # The same per-host lock covers CLI, HBDaily and standalone requests.
        with private_file(self.folder / "refresh.lock", os.O_RDWR | os.O_CREAT, "r+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem("busy", "该主机正在刷新，请等待本次扫描完成。", 409) from None
            with closing(History(self.folder)) as history:
                db = history.db
                prior = db.execute(
                    "SELECT sample FROM hb_requests WHERE request=?", (request_id,)
                ).fetchone()
                result = {"scanning": False}
                if prior:
                    if prior[0] != db.execute("SELECT max(id) FROM samples").fetchone()[0]:
                        raise Problem("stale", "该批次已完成，请查看最新快照", 409)
                else:
                    survey = Survey(self.home)
                    index = ScanIndex(db, self.home)
                    index.prepare(survey, self.folder / "refresh.lock")
                    report = survey.scan()
                    volume = shutil.disk_usage(self.home)
                    report.update(
                        volume_total_bytes=volume.total,
                        batch_id=request_id or secrets.token_hex(16),
                        fallback_reason=index.reason,
                        read_ids=report["measured_projects"],
                        files_checked=sum(v.files for v in survey.cache.values() if v.present)
                        if report["sample_type"] == "full"
                        else sum(
                            v.files
                            for name, v in survey.cache.items()
                            if v.present and name in survey.rechecked
                        ),
                    )
                    history.record(report, volume.free, index=index)
                if snapshot:
                    db.execute("BEGIN")
                    result["snapshot"] = self._format(history.snapshot(0))
                return result

    def budget(self, project_id, limit_bytes):
        with closing(History(self.folder)) as history:
            history.budget(project_id, limit_bytes)
        return {"ok": True}

    def snapshot(self):
        # Read exactly one committed sample, even across concurrent refreshes.
        with closing(History(self.folder, readonly=True)) as history:
            data = history.snapshot(0)
        return self._format(data)

    def _format(self, data):
        points = data["volume_history"]
        total = data.pop("volume_total_bytes", None)
        if total is None and points:
            # Legacy samples stored free space but not the volume capacity.
            total = shutil.disk_usage(self.home).total
        return {
            **data,
            "watching": False,
            "interval_seconds": 0,
            "scanning": False,
            "started_at": None,
            "progress": {"done": 0, "total": 0, "label": ""},
            "last_error": None,
            "disk": {
                "free_bytes": points[-1]["bytes"] if points else 0,
                "total_bytes": total or 0,
                "floor_bytes": 100 * GiB,
            },
        }
