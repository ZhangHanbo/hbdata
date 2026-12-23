"""Ownership changes across one-shot refreshes of an isolated synthetic home."""

from __future__ import annotations

import os
from pathlib import Path
from uuid import uuid4

import pytest

from hbdata import journal, survey
from hbdata.observer import Observer
from hbdata.usage import Reading


@pytest.fixture
def sample(monkeypatch):
    lab = Path(__file__).resolve().parents[1] / ".lab"
    assert not lab.is_symlink()
    case = lab / f"ownership-{uuid4().hex}"
    home, state = case / "home", case / "state"
    state.mkdir(mode=0o700, parents=True)
    for name in ("alpha", "beta", "independent"):
        root = home / "projects" / name
        (root / ".git").mkdir(parents=True)
        (root / "private").write_bytes(os.urandom(8192))
    monkeypatch.delenv("HBDATA_FORCE_FULL", raising=False)

    def refresh(*events):
        def collect(folder, previous, marker):
            assert folder == home and marker.parent == state
            return {"cursor": previous.get("cursor", 0) + 1}, set(map(str, events)), None

        monkeypatch.setattr(journal, "collect", collect)
        # Do not retain an observer, scan cache or database connection across requests.
        return Observer(home, state).request_scan(snapshot=True)["snapshot"]

    return home, state, refresh


def _by_name(snapshot):
    return {project["name"]: project for project in snapshot["projects"]}


def _check_clean_snapshot(home, snapshot, shared_file):
    reference = survey.Survey(home).scan()
    assert snapshot["pending_count"] == 0
    assert {p["id"]: p["used_bytes"] for p in snapshot["projects"]} == {
        p["id"]: p["used_bytes"] for p in reference["projects"]
    }
    assert snapshot["shared_bytes"] == shared_file.stat().st_blocks * 512 > 0
    assert sum(row["files"] for row in snapshot["other"] if row["kind"] == "shared") == 1


def test_new_hard_link_when_only_the_destination_reported_changes(sample):
    home, _, refresh = sample
    src = home / "projects/alpha/private"
    dst = home / "projects/beta/hardlink"
    initial = refresh()
    assert initial["shared_bytes"] == 0
    os.link(src, dst)
    # No event at alpha. Its old private bytes must be removed from the total.
    current = refresh(dst)
    _check_clean_snapshot(home, current, src)
    assert _by_name(current)["alpha"]["used_bytes"] < _by_name(initial)["alpha"]["used_bytes"]
    _check_clean_snapshot(home, refresh(), src)


def test_renamed_shared_owner_keeps_budget_and_retires_old_path(sample):
    home, state, refresh = sample
    old = home / "projects/alpha"
    new = home / "projects/renamed"
    os.link(old / "private", home / "projects/beta/hardlink")
    first = refresh()
    owner = _by_name(first)["alpha"]["id"]
    Observer(home, state).budget(owner, 1 << 27)
    old.rename(new)
    for changes in ((old, new), ()):
        current = refresh(*changes)
        _check_clean_snapshot(home, current, new / "private")
        projects = _by_name(current)
        assert "alpha" not in projects
        assert projects["renamed"]["id"] == owner
        assert projects["renamed"]["limit_bytes"] == 1 << 27


def _simulate_partial_roots(monkeypatch, blocked):
    # Inject a partial reading rather than depending on chmod or the effective UID.
    monkeypatch.setenv("HBDATA_DISABLE_NATIVE", "1")
    real = survey.measure

    def measure(path, children, cancel=None):
        if path in blocked:
            return Reading(
                present=True, device=path.stat().st_dev, allocated=8192, problems={"权限不足"}
            )
        return real(path, children, cancel)

    monkeypatch.setattr(survey, "measure", measure)


def test_partial_shared_and_unassigned_readings_do_not_inflate_totals(sample, monkeypatch):
    home, _, refresh = sample
    blocked = {home / ".cache/pip", home / "datasets/unknown"}
    good = {"shared": home / ".cache/uv", "unassigned": home / "datasets/unmapped"}
    for path in [*blocked, *good.values()]:
        path.mkdir(parents=True)
        (path / "file").write_bytes(os.urandom(16_384))
    prior = refresh()
    _simulate_partial_roots(monkeypatch, blocked)
    current = refresh(*blocked)
    rows = {row["path"]: row for row in current["other"]}
    for path in blocked:
        row = rows[str(path)]
        assert not row["complete"] and row["issue"]
    for kind, path in good.items():
        key = f"{kind}_bytes"
        assert 0 < current[key] == rows[str(path)]["bytes"] < prior[key]
    blocked.clear()
    restored = refresh()
    for kind in good:
        assert restored[f"{kind}_bytes"] == prior[f"{kind}_bytes"]


def test_unreadable_peer_preserves_pending_shared_ownership_until_recovery(sample, monkeypatch):
    home, _, refresh = sample
    source = home / "projects/alpha/private"
    beta = home / "projects/beta"
    os.link(source, beta / "hardlink")
    prior = refresh()
    blocked = {beta}
    _simulate_partial_roots(monkeypatch, blocked)
    current = refresh(beta)
    projects = _by_name(current)
    assert current["pending_count"] == 2
    assert projects["independent"]["complete"]
    for name in ("alpha", "beta"):
        item = projects[name]
        assert item["used_bytes"] is None
        assert item["last_valid_bytes"] == _by_name(prior)[name]["used_bytes"]
        assert item["verified_at"] == _by_name(prior)[name]["verified_at"]
    assert any(
        row["kind"] == "shared" and not row["complete"] and row["issue"] for row in current["other"]
    )
    blocked.clear()
    _check_clean_snapshot(home, refresh(), source)
