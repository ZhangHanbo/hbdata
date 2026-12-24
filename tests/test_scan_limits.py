"""Resource and attribution faults using only new, private synthetic homes."""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from hbdata import survey, usage
from hbdata.catalog import Problem
from hbdata.scan_limits import Counter, ScanLimits


@pytest.fixture
def home():
    lab = Path(__file__).resolve().parents[1] / ".lab"
    assert not lab.is_symlink()
    folder = lab / f"limits-{uuid4().hex}"
    folder.mkdir(parents=True, mode=0o700)
    for name in ("alpha", "beta"):
        project = folder / "projects" / name
        (project / ".git").mkdir(parents=True)
        (project / "file").write_bytes(os.urandom(16384))
    return folder


def projects(report):
    return {p["name"]: p for p in report["projects"]}


def scan(home, **kw):
    return survey.Survey(home, limits=ScanLimits(**kw))


def check_partial(report):
    rows = projects(report)
    assert not rows["alpha"]["complete"]
    assert rows["alpha"]["used_bytes"] is None
    assert any(r["issue"] for r in rows["alpha"]["roots"])
    assert rows["beta"]["complete"]
    assert rows["beta"]["used_bytes"] >= 16384


def test_shared_allowance_for_project_and_data_root(home):
    other = home / ".local/share/alpha"
    other.mkdir(parents=True)
    for i in range(4):
        (other / str(i)).touch()
    # Both roots would individually fit. Their combined project cost cannot.
    check_partial(scan(home, project_entries=5).scan())


def test_limits_cover_dependencies_even_when_discovery_skips_them(home):
    deps = home / "projects/alpha/node_modules"
    deps.mkdir()
    for i in range(40):
        (deps / str(i)).touch()
    check_partial(scan(home, project_entries=12).scan())
    check_partial(scan(home, total_entries=12, workers=1).scan())


def test_hard_link_limit_keeps_unrelated_project(home):
    folder = home / "projects/alpha"
    for i in range(6):
        os.link(folder / "file", folder / str(i))
    check_partial(scan(home, links=3).scan())


def test_deadline_classifies_slow_root_without_blocking_peer(home, monkeypatch):
    original = survey.measure

    def slow(path, children, cancel):
        if path.name == "alpha":
            # Simulate the scope clock running out, not a real blocked device.
            cancel.deadline = time.monotonic() - 1
        return original(path, children, cancel)

    monkeypatch.setattr(survey, "measure", slow)
    check_partial(scan(home).scan())


def test_cancel_during_a_flat_directory_and_before_discovery(home, monkeypatch):
    engine = scan(home, workers=1)
    engine.cancel_event.set()
    with pytest.raises(InterruptedError):
        engine.scan()
    engine.cancel_event.clear()
    for i in range(40):
        (home / "projects/alpha" / f"file-{i}").touch()
    original = Counter.step
    seen = []

    def interrupt(self, *args, **kwargs):
        if self.project:
            seen.append(1)
            if len(seen) == 4:
                engine.cancel_event.set()
        return original(self, *args, **kwargs)

    monkeypatch.setattr(Counter, "step", interrupt)
    with pytest.raises(InterruptedError):
        engine.scan()
    assert len(seen) == 4
    assert not engine.cache


@pytest.mark.parametrize("limit", ["discovery_entries", "association_entries", "roots"])
def test_unknown_boundaries_cannot_publish_a_partial_inventory(home, limit):
    with pytest.raises(Problem) as caught:
        scan(home, **{limit: 1}).scan()
    assert caught.value.code == "unavailable"


def test_alias_accounting_respects_local_volume_case_rules(home):
    project = home / "projects/hbdaily"
    project.mkdir()
    mixed = home / ".local/share/HBDaily"
    lower = mixed.with_name("hbdaily")
    mixed.mkdir(parents=True)
    file = mixed / "payload"
    file.write_bytes(os.urandom(16384))
    if lower.exists():
        assert mixed.samefile(lower)
        expected = usage.measure(mixed, set()).allocated
    else:
        lower.mkdir()
        (lower / "other").write_bytes(os.urandom(16384))
        expected = sum(usage.measure(p, set()).allocated for p in (mixed, lower))
    report = scan(home).scan()
    row = projects(report)["hbdaily"]
    assert row["complete"] and row["external_bytes"] == expected
    if lower.samefile(mixed):
        assert set(report["aliases"]) & {str(lower), str(mixed)}
    else:
        assert not report["aliases"]


def test_same_batch_link_appearing_after_source_was_read(home, monkeypatch):
    exercise_race(home, monkeypatch, None)


def exercise_race(home, monkeypatch, native):
    engine = scan(home, workers=1)
    source = home / "projects/alpha/file"
    extra = home / "projects/beta/new-link"
    target, name = (native, "measure_fast") if native else (survey, "measure")
    if native:
        engine.optimized = True
    actual = getattr(target, name)
    order = []

    def link_in_between(path, children, cancel):
        order.append(path.name)
        if path.name == "beta" and not extra.exists():
            assert "alpha" in order
            os.link(source, extra)
        return actual(path, children, cancel)

    monkeypatch.setattr(target, name, link_in_between)
    report = engine.scan()
    assert order.count("alpha") == 2
    current = projects(report)
    assert all(p["complete"] for p in current.values())
    assert current["alpha"]["used_bytes"] == usage.measure(source.parent, set()).allocated
    assert sum(r["bytes"] for r in report["other"]) == source.stat().st_blocks * 512


def test_rate_pacing_yields_and_cancels(home):
    from hbdata.scan_limits import Budget

    stop = threading.Event()
    guard = Counter(Budget(ScanLimits(entries_per_second=10), stop), "alpha")
    attempted = []

    def cancel_when_waiting(delay):
        attempted.append(delay)
        stop.set()

    stop.wait = cancel_when_waiting
    with pytest.raises(InterruptedError):
        guard.step(128)
    assert attempted and attempted[0] > 1


def test_native_reads_enforce_entry_and_link_limits(home, monkeypatch):
    from hbdata import native

    if not native.available():
        pytest.skip("Build the optional reader first with python scripts/build_native.py")
    folder = home / "projects/alpha"
    for i in range(150):
        os.link(folder / "file", folder / str(i))
    monkeypatch.setattr(usage, "measure", lambda *_: pytest.fail("limit triggered a second walk"))
    for kw in ({"project_entries": 10}, {"links": 5}):
        engine = scan(home, **kw)
        engine.optimized = True
        check_partial(engine.scan())


def test_native_hardlink_race(home, monkeypatch):
    from hbdata import native

    if not native.available():
        pytest.skip("Build the optional reader first with python scripts/build_native.py")
    exercise_race(home, monkeypatch, native)


def test_oversized_legacy_index_not_loaded(home, monkeypatch):
    import sqlite3
    from contextlib import closing

    from hbdata import scan_index
    from hbdata.history import SCHEMA

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA + scan_index.SCHEMA)
        db.execute("INSERT INTO hb_roots VALUES (?, ?)", ("prior", "x" * 2048))
        monkeypatch.setattr(scan_index, "_MAX_INDEX_BYTES", 128)
        index = scan_index.ScanIndex(db, home)
        assert index.reset and not index.valid and not index.before
        assert db.execute("SELECT count(*) FROM hb_roots").fetchone()[0] == 1


def test_budget_expiry_during_verification_does_not_block_unrelated_project(home, monkeypatch):
    alpha = home / "projects/alpha"
    os.link(alpha / "file", alpha / "hard-link")
    actual = survey.measure
    calls = []

    def timed(path, children, cancel):
        if path == alpha:
            calls.append(1)
            if len(calls) == 2:
                cancel.deadline = time.monotonic() - 1
        return actual(path, children, cancel)

    monkeypatch.setattr(survey, "measure", timed)
    check_partial(scan(home).scan())
    assert len(calls) == 2


def test_only_local_positive_bounded_overrides(home, monkeypatch):
    monkeypatch.setenv("HBDATA_SCAN_PROJECT_ENTRIES", "1")
    assert survey.Survey(home).limits.project_entries == 1
    monkeypatch.setenv("HBDATA_SCAN_PROJECT_ENTRIES", "-1")
    with pytest.raises(ValueError, match="HBDATA_SCAN_PROJECT_ENTRIES"):
        survey.Survey(home)
