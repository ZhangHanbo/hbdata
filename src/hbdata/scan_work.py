"""Bounded, cooperative metering of independent projects for one manual refresh."""

from __future__ import annotations

import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path

from .scan_limits import Counter, Exhausted
from .usage import Reading

_CHANGED = {"扫描期间发生变动", "扫描期间目录已被替换", "扫描期间根目录已被替换"}


def _measure(reader, path, cuts, token):
    try:
        token.check()
        result = reader(Path(path), cuts[path], token)
        if result.problems & _CHANGED:
            token.check()
            result = reader(Path(path), cuts[path], token)
        token.finish()
        return result
    except Exhausted as exc:
        token.account.exhausted = str(exc)
        return Reading(problems={str(exc)})


def _batch(paths, rows, reader, cuts, budget, readings, tick):
    # Never enqueue the full inventory. Serialise roots with the same payer so
    # its code, external data, retries and link checks share one allowance.
    groups = {}
    for path in sorted(paths):
        owner = rows[path]["project_id"] or path
        groups.setdefault(owner, []).append(path)

    def meter(owner, group):
        return [(path, _measure(reader, path, cuts, Counter(budget, owner))) for path in group]

    pending = set()
    groups_iter = iter(groups.items())
    completed = 0
    with ThreadPoolExecutor(
        max_workers=budget.limits.workers, thread_name_prefix="hbdata-usage"
    ) as pool:
        try:
            while True:
                if budget.cancel.is_set():
                    raise InterruptedError
                while len(pending) < budget.limits.workers:
                    item = next(groups_iter, None)
                    if item is None:
                        break
                    pending.add(pool.submit(meter, *item))
                if not pending:
                    break
                done, pending = wait(pending, timeout=0.1, return_when=FIRST_COMPLETED)
                for task in done:
                    for path, reading in task.result():
                        readings[path] = reading
                        completed += 1
                        if tick:
                            tick(completed, rows[path]["label"])
        except BaseException:
            budget.cancel.set()
            for task in pending:
                task.cancel()
            raise


def _links(readings):
    return {(r.device, inode) for r in readings.values() for inode in r.links}


def meter_roots(rows, changed, cuts, reader, budget, cache, tick):
    readings = {p: cache[p] for p in rows if p not in changed}
    started = time.time_ns()
    _batch(changed, rows, reader, cuts, budget, readings, tick)
    # A new hard link may only produce an event on the destination. Even in a
    # full pass its source can have been read earlier as a single-link file.
    # Include already-scanned peers when ctime is within our pass (allow for
    # filesystems whose timestamp precision is only one second).
    fresh = {
        readings[p].device
        for p in changed
        if readings[p].links and readings[p].link_change_ns >= started - 1_000_000_000
    }
    unknown = set()
    if len(changed) < len(rows):
        known = _links(cache)
        unknown = {
            readings[p].device
            for p in changed
            for i in readings[p].links
            if (readings[p].device, i) not in known
        }
    verify = {
        p
        for p, r in readings.items()
        if not r.problems and (r.device in fresh or (p not in changed and r.device in unknown))
    }
    if not verify:
        return readings, False

    # Only one extra pass. Ongoing changes must not lead to infinite retries
    # or a shared inode charged both as a private file and a shared file.
    previous = _links(readings)
    previous_links = {p: readings[p] for p in verify if readings[p].links}
    verification_start = time.time_ns()
    changed.update(verify)
    _batch(verify, rows, reader, cuts, budget, readings, None)
    current = _links(readings)
    # If a root exhausts its allowance in the second pass, only owners
    # sharing those old inodes lose confidence. Do not block healthy peers.
    lost = {
        (old.device, ino)
        for p, old in previous_links.items()
        if readings[p].problems
        for ino in old.links
    }
    unstable = {dev for dev, _ in (previous ^ current) - lost}
    for path in verify:
        r = readings[path]
        if r.link_change_ns >= verification_start:
            unstable.add(r.device)
    for path in verify:
        r = readings[path]
        if r.device in unstable or (lost and any((r.device, i) in lost for i in r.links)):
            r.problems.add("硬链接在复核期间发生变动")
    return readings, True
