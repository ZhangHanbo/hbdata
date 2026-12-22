"""APFS feasibility test using synthetic local data only. Keep every trial for review."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import statistics
import time
from pathlib import Path
from uuid import uuid4

from hbdata import storage

GIB = 1024**3


def available(path: Path) -> int:
    stats = os.statvfs(path)
    return stats.f_bavail * stats.f_frsize


def settle(path: Path) -> list[int]:
    samples = []
    for _ in range(5):
        time.sleep(0.2)
        samples.append(available(path))
    return samples


def write(path: Path, data: bytes):
    with path.open("xb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def trial(root: Path, count: int, views: int, file_size: int, reserve: int) -> dict:
    baseline = root / "seed"
    baseline.mkdir()
    for i in range(count):
        # Pseudorandom, reproducible and unique. No real project is sampled.
        write(
            baseline / f"sample-{i:06}.bin", hashlib.shake_256(f"hbdata-{i}".encode()).digest(file_size)
        )
    expected = storage.scan(baseline)
    result = {
        "os": platform.platform(),
        "python": platform.python_version(),
        "trial": root.name,
        "files_per_view": count,
        "views": views,
        "file_size": file_size,
        "manifest_digest": expected["digest"],
        "logical_per_view": expected["bytes"],
        "groups": {},
    }
    for mode in ("copy", "clone"):
        before = settle(root)
        if min(before) - reserve < (views + 1) * (file_size + 8192) * count:
            raise RuntimeError("Not enough safe space for this group")
        group = root / mode
        start = time.perf_counter()
        group.mkdir()
        store = group / "objects"
        storage.ingest(baseline, store, expected)
        write(group / "manifest.json", json.dumps(expected, sort_keys=True).encode())
        prepared = time.perf_counter()
        copied = 0
        durations = []
        for i in range(views):
            if available(root) - reserve < (file_size + 8192) * count:
                raise RuntimeError("Approaching the disk protection floor")
            started = time.perf_counter()
            copied += storage.materialize(
                store, expected, group / str(i), writable=True, clone=mode == "clone"
            )
            durations.append(time.perf_counter() - started)
        after = settle(root)
        measured = {
            "free_before": before,
            "free_after": after,
            "free_delta": statistics.median(before) - statistics.median(after),
            "ingest_seconds": prepared - start,
            "create_views_seconds": sum(durations),
            "median_seconds": statistics.median(durations),
            "cloned_files": count * views - copied // file_size,
            "copied_files": copied // file_size,
        }
        result["groups"][mode] = measured
        print(mode, json.dumps(measured), flush=True)
        for i in range(views):
            if storage.scan(group / str(i)) != expected:
                raise RuntimeError("Manifest mismatch")
        first = group / "0" / "sample-000000.bin"
        with first.open("r+b") as stream:
            byte = stream.read(1)[0]
            stream.seek(0)
            stream.write(bytes([byte ^ 1]))
            stream.flush()
            os.fsync(stream.fileno())
        digest = hashlib.sha256(first.read_bytes()).hexdigest()
        if digest == expected["files"][0]["sha256"]:
            raise RuntimeError("Mutation failed")
        for i in range(1, views):
            view = group / str(i) / first.name
            if hashlib.sha256(view.read_bytes()).hexdigest() != expected["files"][0]["sha256"]:
                raise RuntimeError("Mutation leaked to a sibling view")
        storage.verify(store, expected)
        recovery = group / "recovery"
        storage.materialize(store, expected, recovery, writable=False, clone=mode == "clone")
        if storage.scan(recovery) != expected:
            raise RuntimeError("Recovery failed")
        measured.update(verified_views=views, isolated=True, restored=True)
    full = result["groups"]["copy"]["free_delta"]
    cow = result["groups"]["clone"]["free_delta"]
    result["observed_delta_reduction"] = 1 - cow / full if 0 < cow < full else None
    result["warning"] = (
        "Shared live volume. Free-space deltas may include unrelated writes and reclamation."
    )
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--files", type=int, default=128)
    parser.add_argument("--views", type=int, default=4)
    parser.add_argument("--bytes-per-file", type=int, default=4096)
    args = parser.parse_args()
    if args.files < 1 or args.views < 2 or not 1 <= args.bytes_per_file <= 16 * 1024 * 1024:
        parser.error("Positive file count, at least 2 views and 1 B to 16 MiB per file required")
    lab = Path(__file__).resolve().parents[1] / ".lab"
    if lab.is_symlink():
        parser.error("Refusing symlinked lab directory")
    lab.mkdir(mode=0o700, exist_ok=True)
    # Two full-copy upper bounds, two stores, two restores, one seed and metadata.
    ceiling = (2 * args.views + 5) * args.files * (args.bytes_per_file + 8192)
    reserve = 100 * GIB
    if ceiling > min(4 * GIB, available(lab) - reserve):
        parser.error("Would exceed the isolated test ceiling or 100 GiB free-space floor")
    root = lab / ("bench-" + uuid4().hex)
    root.mkdir(mode=0o700)
    print("Retained trial:", root, flush=True)
    result = trial(root, args.files, args.views, args.bytes_per_file, reserve)
    write(root / "result.json", json.dumps(result, indent=2).encode())
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
