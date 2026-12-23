"""Use only disposable synthetic files for native/reference comparisons."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest

from hbdata import native, usage


@pytest.fixture
def tree():
    lab = Path(__file__).resolve().parents[1] / ".lab"
    assert not lab.is_symlink()
    root = lab / f"native-test-{uuid4().hex}"
    root.mkdir(parents=True)
    return root


@pytest.fixture
def fast(monkeypatch):
    if not native.available():
        pytest.skip("Build the optional reader first with python scripts/build_native.py")
    reference = usage.measure
    monkeypatch.setattr(usage, "measure", lambda *args: pytest.fail("Unexpected Python fallback"))
    return reference


def test_disabled_or_unavailable_uses_reference_reader(tree, monkeypatch):
    (tree / "file").write_bytes(b"hello")
    expected = usage.measure(tree, set())
    monkeypatch.setenv("HBDATA_DISABLE_NATIVE", "1")
    assert not native.available()
    assert native.measure_fast(tree, set()) == expected
    monkeypatch.delenv("HBDATA_DISABLE_NATIVE")
    monkeypatch.setattr(native, "_library", lambda: None)
    assert not native.available()
    assert native.measure_fast(tree, set()) == expected


@pytest.mark.parametrize("problem", [None, OSError("read interrupted")])
def test_discard_incomplete_native_readings(tree, monkeypatch, problem):
    def incomplete(*args):
        if problem is not None:
            raise problem

    monkeypatch.setattr(native, "available", lambda: True)
    monkeypatch.setattr(native, "_read", incomplete)
    (tree / "file").write_bytes(b"new contents")
    assert native.measure_fast(tree, set()) == usage.measure(tree, set())


def test_symlink_component_and_missing_roots_never_followed(tree):
    real = tree / "real" / "sub"
    real.mkdir(parents=True)
    (real / "file").write_bytes(b"abc")
    alias = tree / "link"
    alias.symlink_to(real.parent, target_is_directory=True)
    for path in (alias, alias / "sub", tree / "nonexistent"):
        got = native.measure_fast(path, set())
        assert not got.present and got.problems
        assert got == usage.measure(path, set())


def test_cancelled_scan_aborts(tree):
    stopped = Event()
    stopped.set()
    with pytest.raises(InterruptedError):
        native.measure_fast(tree, set(), stopped)


def test_directory_allocation_and_special_files(tree, fast):
    root = tree / "example"
    external = tree / "external"
    root.mkdir()
    external.mkdir()
    (root / "empty").touch()
    (root / "large").write_bytes(os.urandom(32_000))
    with (root / "sparse").open("wb") as file:
        file.seek(1 << 24)
        file.write(b"tail")
    (external / "unrelated").write_bytes(os.urandom(4096))
    (root / "symlink").symlink_to(external)
    (root / "dangling").symlink_to("missing")
    os.mkfifo(root / "fifo")
    if sys.platform == "darwin":
        with (root / "large" / "..namedfork" / "rsrc").open("wb") as fork:
            fork.write(os.urandom(80_000))
    got = native.measure_fast(root, set())
    assert got == fast(root, set())
    assert got.files == 3


@pytest.mark.parametrize("threads", ["1", "2"])
def test_many_directories_partitions_and_hardlinks(tree, fast, monkeypatch, threads):
    monkeypatch.setenv("HBDATA_NATIVE_THREADS", threads)
    cuts = set()
    shared = tree / "file"
    shared.write_bytes(os.urandom(8192))
    for i in range(24):
        folder = tree / f"δ-目录-{i:02d}"
        nested = folder / "nested"
        nested.mkdir(parents=True)
        (nested / "data").write_bytes(os.urandom(8192))
        if i % 3:
            cuts.add(str(nested))
        os.link(shared, folder / "shared")
        os.link(shared, folder / "duplicate")
        for j in range(60):
            (folder / f"item-{j:03d}").touch()
    expected = fast(tree, cuts)
    assert expected.links == {shared.stat().st_ino: shared.stat().st_blocks * 512}
    for _ in range(3):
        assert native.measure_fast(tree, cuts, Event()) == expected
    assert native.measure_fast(tree, set()) == fast(tree, set())


def test_flat_directory_multiple_batches_and_in_place_growth(tree, fast):
    for i in range(1200):
        (tree / (f"sample-{i}" + "x" * 75)).touch()
    first = native.measure_fast(tree, set())
    assert first == fast(tree, set())
    log = tree / ("sample-0" + "x" * 75)
    with log.open("ab") as file:
        file.write(os.urandom(32_768))
    second = native.measure_fast(tree, set())
    assert second == fast(tree, set())
    assert first.files == second.files == 1200
    assert second.allocated > first.allocated
