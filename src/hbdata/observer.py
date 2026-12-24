"""One-shot, lock-serialized observation writes. No scheduler or persistent worker."""

from __future__ import annotations

import re
import secrets
import shutil
import sqlite3
import threading
from contextlib import closing, contextmanager
from pathlib import Path

from . import history_queue as fifo
from . import history_safety as safety
from . import monitor_runtime as runtime
from .catalog import GiB, Problem
from .history import History
from .survey import Survey


@contextmanager
def _errors():
    try:
        yield
    except sqlite3.Error as exc:
        raise safety.db_problem(exc) from exc


class Observer:
    def __init__(self, home: Path, folder: Path):
        self.home = home
        self.folder = folder

    def request_scan(self, *, snapshot=False, request_id=None, base_id=None):
        """Synchronous library entry. All user-facing entry points supervise in a child."""
        runtime.validate(request_id, base_id)
        with _errors(), runtime.writer(self.folder, request_id or secrets.token_hex(16)):
            return self._scan(snapshot, request_id, base_id, threading.Event())

    def _scan(self, snapshot, request_id, base_id, cancel):
        folder = safety.active(self.folder)
        result = {"scanning": False}
        survey = Survey(self.home)
        survey.cancel_event = cancel
        index = None
        with closing(History(folder, readonly=True)) as prior:
            if fifo.check_request(prior.db, request_id, base_id):
                if snapshot:
                    result["snapshot"] = self._format(prior.snapshot(0))
                return result
            if fifo.exists(prior.db, "hb_roots"):
                from .scan_index import ScanIndex

                index = ScanIndex(prior.db, self.home)
                index.prepare(survey, self.folder / "refresh.lock")
        report = survey.scan()
        if cancel.is_set():
            raise InterruptedError
        volume = shutil.disk_usage(self.home)
        report.update(
            volume_total_bytes=volume.total,
            batch_id=request_id or secrets.token_hex(16),
            fallback_reason=index.reason if index else None,
            read_ids=report["measured_projects"],
            files_checked=sum(
                v.files
                for name, v in survey.cache.items()
                if v.present and (report["sample_type"] == "full" or name in survey.rechecked)
            ),
        )
        if safety.capacity(folder):
            try:
                with closing(History(folder)) as history:
                    history.record(report, volume.free, index=index, cancel=cancel)
            except Problem as exc:
                if exc.code != "space":
                    raise
            except sqlite3.Error as exc:
                if safety.db_problem(exc).code != "space":
                    raise
            except OSError as exc:
                if exc.errno not in {28, 69, 122}:
                    raise
            else:
                if snapshot:
                    try:
                        with closing(History(folder, readonly=True)) as history:
                            result["snapshot"] = self._format(history.snapshot(0))
                    except (OSError, sqlite3.Error, Problem, ValueError, MemoryError):
                        raise Problem("read_after_write", "已保存，请重试读取", 503) from None
                return result
        # No writes to the real catalog for a preview, including the incremental cursor.
        with (
            closing(History(folder, readonly=True)) as previous,
            closing(History.preview(previous)) as preview,
        ):
            old = previous.snapshot(0)
            preview.record(report, volume.free, cancel=cancel)
            data = preview.snapshot(0)
            stored = {p["id"]: p for p in old["projects"]}
            for project in data["projects"]:
                row = stored.get(project["id"], {})
                for field in (
                    "history",
                    "delta_bytes",
                    "delta_day_bytes",
                    "forecast_days",
                    "baseline_bytes",
                ):
                    project[field] = row.get(field, [] if field == "history" else None)
            for field in (
                "last_scan",
                "last_success",
                "last_full_scan",
                "volume_history",
                "sample_count",
                "latest_id",
                "evict_next",
                "oldest_at",
                "evict_through",
            ):
                data[field] = old[field]
            data["saved"] = False
            data["warnings"].append("历史库或磁盘可用空间不足，本次结果未保存。")
            if snapshot:
                result["snapshot"] = self._format(data, free=volume.free)
            else:
                result["saved"] = False
        return result

    def budget(self, project_id, limit_bytes):
        with _errors(), runtime.writer(self.folder):
            folder = safety.active(self.folder)
            safety.preflight(folder)
            if not safety.capacity(folder):
                raise Problem("space", "磁盘或监控库空间不足，预算未修改", 507)
            with closing(History(folder)) as history:
                history.budget(project_id, limit_bytes)
        return {"ok": True}

    def recover(self, confirm):
        if confirm is not True:
            raise Problem("invalid", "请明确确认修复监控记录", 422)
        with _errors(), runtime.writer(self.folder):
            return safety.recover(self.folder)

    def cancel(self, request_id):
        if not request_id:
            raise Problem("invalid", "请提供刷新请求编号", 422)
        return {"ok": runtime.running(self.folder, request_id)}

    def detail(self, project_id, latest_id=None):
        if not isinstance(project_id, str) or not re.fullmatch("prj_[a-f0-9]{24}", project_id):
            raise Problem("invalid", "无效的项目编号", 422)
        with _errors(), closing(History(safety.active(self.folder), readonly=True)) as history:
            item = history.snapshot(0, project_id=project_id)
            if "id" not in item:
                raise Problem("not_found", "找不到项目", 404)
            if latest_id is not None and latest_id != item["latest_id"]:
                raise Problem("stale", "记录已更新，请重新读取", 409)
            return item

    def snapshot(self):
        with _errors(), closing(History(safety.active(self.folder), readonly=True)) as history:
            data = history.snapshot(0)
        return self._format(data, scanning=runtime.running(self.folder))

    def _format(self, data, *, free=None, scanning=False):
        points = data["volume_history"]
        total = data.pop("volume_total_bytes", None)
        if total is None and points:
            total = shutil.disk_usage(self.home).total
        return {
            **data,
            "watching": False,
            "interval_seconds": 0,
            "scanning": scanning,
            "started_at": None,
            "progress": {"done": 0, "total": 0, "label": ""},
            "last_error": None,
            "disk": {
                "free_bytes": free if free is not None else (points[-1]["bytes"] if points else 0),
                "total_bytes": total or 0,
                "floor_bytes": 100 * GiB,
            },
        }
