"""Cooperative per-refresh limits. A separate supervisor bounds stuck system calls."""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass


class Exhausted(RuntimeError):
    """Discard this scope's reading. It is unsafe to publish a truncated total."""


@dataclass(frozen=True)
class ScanLimits:
    workers: int = 2
    project_entries: int = 3_000_000
    project_seconds: int = 90
    total_entries: int = 12_000_000
    links: int = 200_000
    roots: int = 8192
    claims: int = 32768
    discovery_entries: int = 2_000_000
    association_entries: int = 500_000
    entries_per_second: int = 160_000
    cpu_percent: int = 80

    @classmethod
    def configured(cls):
        # Only explicit local process settings. No repository-supplied configuration.
        values = {}
        for key, ceiling in (
            ("project_entries", 12_000_000),
            ("project_seconds", 480),
            ("entries_per_second", 320_000),
            ("cpu_percent", 100),
        ):
            name = "HBDATA_SCAN_" + key.upper()
            value = os.environ.get(name)
            if value is not None:
                if not value.isascii() or not value.isdigit() or not 1 <= int(value) <= ceiling:
                    raise ValueError(f"{name} must be between 1 and {ceiling}")
                values[key] = int(value)
        return cls(**values)


@dataclass
class Account:
    entries: int = 0
    elapsed: float = 0.0
    exhausted: str | None = None


class Budget:
    """Share entry and CPU pacing between discovery and all concurrent readers."""

    def __init__(self, limits, cancel):
        self.limits = limits
        self.cancel = cancel
        self.lock = threading.Lock()
        self.started = self.next_io = time.monotonic()
        self.cpu = time.process_time()
        self.entries = self.links = 0
        self.accounts = {}

    def admit(self, entries, links, metered):
        # At most one small burst per reader. No lock held while waiting.
        with self.lock:
            if metered:
                if self.links + links > self.limits.links:
                    raise Exhausted("达到本轮硬链接上限")
                if self.entries + entries > self.limits.total_entries:
                    raise Exhausted("达到本轮计量条目上限")
                self.entries += entries
                self.links += links
            self.next_io = max(time.monotonic() - 0.02, self.next_io)
            self.next_io += entries / self.limits.entries_per_second
            # Permit short bursts. Charge process CPU, including native helper threads.
            elapsed = time.process_time() - self.cpu
            cpu_due = self.started + elapsed * 100 / self.limits.cpu_percent - 0.02
            return max(self.next_io, cpu_due)


class Counter:
    """One reader, including any fallback and retry work on behalf of its owner."""

    def __init__(self, budget, owner=None):
        self.budget = budget
        self.cancel = budget.cancel
        self.limits = budget.limits
        self.project = owner is not None
        self.pending = 0
        self.links = 0
        self.started = time.monotonic()
        self.account = budget.accounts.setdefault(owner, Account()) if self.project else Account()
        self.deadline = (
            self.started + self.limits.project_seconds - self.account.elapsed
            if self.project
            else float("inf")
        )
        self.max_entries = (
            self.limits.project_entries
            if self.project
            else (self.limits.discovery_entries + self.limits.association_entries)
        )

    def is_set(self):
        return self.cancel.is_set()

    def check(self):
        if self.is_set():
            raise InterruptedError
        if self.account.exhausted:
            raise Exhausted(self.account.exhausted)
        if time.monotonic() >= self.deadline:
            raise Exhausted("项目核查超时")

    def step(self, entries=1, links=0, *, flush=False):
        self.account.entries += entries
        if self.account.entries > self.max_entries:
            raise Exhausted("项目计量条目超限" if self.project else "目录发现或关联条目超限")
        self.pending += entries
        self.links += links
        if self.pending < 128 and not flush and self.links < 128:
            return
        self.check()
        due = self.budget.admit(self.pending, self.links, self.project)
        self.pending = self.links = 0
        if due > time.monotonic():
            self.cancel.wait(max(0, min(due, self.deadline) - time.monotonic()))
            self.check()

    def finish(self):
        self.step(0, flush=True)
        self.account.elapsed += time.monotonic() - self.started
