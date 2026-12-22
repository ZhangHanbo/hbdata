"""One-shot storage measurements. No watcher, scheduler or resident workers."""

from __future__ import annotations

import fcntl
import os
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

    def request_scan(self):
        # The same per-host lock covers CLI, HBDaily and standalone requests.
        with private_file(self.folder / "refresh.lock", os.O_RDWR | os.O_CREAT, "r+b") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Problem("busy", "该主机正在刷新，请等待本次扫描完成。", 409) from None
            report = Survey(self.home).scan()
            volume = shutil.disk_usage(self.home)
            report["volume_total_bytes"] = volume.total
            with closing(History(self.folder)) as history:
                history.record(report, volume.free)
        return {"scanning": False}

    def budget(self, project_id, limit_bytes):
        with closing(History(self.folder)) as history:
            history.budget(project_id, limit_bytes)
        return {"ok": True}

    def snapshot(self):
        # Read exactly one committed sample, even across concurrent refreshes.
        with closing(History(self.folder, readonly=True)) as history:
            data = history.snapshot(0)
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
