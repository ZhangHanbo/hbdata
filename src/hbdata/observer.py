"""Background coordinator. Event coalescing, bounded concurrency and periodic reconciliation."""

from __future__ import annotations

import logging
import shutil
import threading
import time
from pathlib import Path

from .catalog import GiB, Problem
from .events import DirectoryEvents
from .history import History, iso
from .survey import Survey

log = logging.getLogger(__name__)


class Observer:
    def __init__(self, home: Path, folder: Path, *, interval=900, cooldown=90, debounce=8, watch=True):
        self.home = home
        self.interval = interval
        self.cooldown = cooldown
        self.debounce = debounce
        self.watch_enabled = watch
        self.history = History(folder)
        self.survey = Survey(home)
        self.closed = threading.Event()
        self.cond = threading.Condition()
        self.worker = threading.Thread(target=self._run, name="HBData-observer", daemon=True)
        self.events = None
        self.full_due = 0
        self.last_done = 0
        self.start_dirty = None
        self.changed = set()
        self.resync = False
        self.requested = False
        self.scanning = False
        self.started_at = None
        self.busy = {"done": 0, "total": 0, "label": "等待首次扫描"}
        self.last_error = None

    def _watch(self):
        if not self.watch_enabled:
            return
        paths = {
            self.home / name
            for name in ("projects", "research", "datasets", "models", "papers")
            if (self.home / name).is_dir() and not (self.home / name).is_symlink()
        }
        for raw in self.survey.active:
            path = Path(raw)
            if not any(p in paths for p in path.parents):
                paths.add(path)
        minimal = {p for p in paths if not any(q in paths for q in p.parents)}
        requested = tuple(sorted(map(str, minimal)))
        if self.events and self.events.active and self.events.paths == requested:
            return
        new = DirectoryEvents(requested, self.notify)
        new.start()
        old = self.events
        self.events = new
        if old:
            old.close()

    def notify(self, paths):
        now = time.monotonic()
        with self.cond:
            if paths is None or len(self.changed) + len(paths) > 4096:
                self.resync = True
                self.changed.clear()
            elif not self.resync:
                self.changed.update(paths)
            if self.start_dirty is None:
                self.start_dirty = now
            self.cond.notify()

    def progress(self, done, total, label):
        with self.cond:
            self.busy = {"done": done, "total": total, "label": label}

    def request_scan(self):
        with self.cond:
            if not self.scanning:
                self.requested = True
                self.cond.notify()
            return {"scanning": True}

    def start(self):
        self.request_scan()
        self.worker.start()

    def close(self):
        self.closed.set()
        with self.cond:
            self.cond.notify()
        if self.worker.is_alive():
            self.worker.join()
        if self.events:
            self.events.close()
        self.history.close()

    def _run(self):
        while not self.closed.is_set():
            with self.cond:
                now = time.monotonic()
                due = self.full_due
                if self.start_dirty is not None:
                    due = min(
                        due, max(self.last_done + self.cooldown, self.start_dirty + self.debounce)
                    )
                if not self.requested and now < due:
                    self.cond.wait(timeout=min(due - now, 30))
                    continue
                full = self.requested or self.resync or now >= self.full_due
                dirty = None if full else set(self.changed)
                self.requested = False
                self.changed.clear()
                self.resync = False
                self.start_dirty = None
                self.scanning = True
                self.started_at = iso(time.time())
                self.busy = {"done": 0, "total": 0, "label": "准备扫描"}
            try:
                if not self.events:
                    self._watch()
                report = self.survey.scan(dirty=dirty, progress=self.progress, cancel=self.closed)
                if self.closed.is_set():
                    break
                self.history.record(report, shutil.disk_usage(self.home).free)
                self.last_error = None
                if full:
                    self.full_due = time.monotonic() + self.interval
                self._watch()
            except Exception as exc:
                if self.closed.is_set():
                    break
                self.last_error = (
                    exc.message
                    if isinstance(exc, Problem)
                    else "本轮扫描未完成，保留上次结果。请核对目录权限和监控记录。"
                )
                log.exception("Scan failed: %s", type(exc).__name__)
                self.full_due = time.monotonic() + min(self.interval, 120)
            finally:
                with self.cond:
                    self.last_done = time.monotonic()
                    self.scanning = False
                    self.cond.notify_all()

    def snapshot(self):
        with self.cond:
            status = {
                "scanning": self.scanning or self.requested,
                "started_at": self.started_at,
                "progress": self.busy,
                "last_error": self.last_error,
                "interval_seconds": self.interval,
                "watching": bool(self.events and self.events.active),
            }
        volume = shutil.disk_usage(self.home)
        return {
            **self.history.snapshot(self.interval),
            **status,
            "disk": {"free_bytes": volume.free, "total_bytes": volume.total, "floor_bytes": 100 * GiB},
        }
