"""Never touch real data, retain all synthetic roots and failed attempts under .lab."""

import json
import sqlite3
import stat
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest

from hbdata.backup import RecoveryError, backup, restore
from hbdata.jobs import Jobs
from hbdata.storage import StorageError, scan


class OfflineTests(unittest.TestCase):
    @pytest.fixture(autouse=True)
    def _volume(self, managed_volume):
        self.register_volume = managed_volume

    def setUp(self):
        lab = Path(__file__).resolve().parents[1] / ".lab"
        self.assertFalse(lab.is_symlink())
        self.root = lab / f"offline-{uuid4().hex}"
        if hasattr(self, "register_volume"):
            self.register_volume(self.root)
        self.root.mkdir(mode=0o700, parents=True)
        self.source = self.root / "source"
        self.snapshot = self.root / "backup"
        self.target = self.root / "restored"
        with closing(Jobs(self.source)) as jobs:
            details = jobs.register("example")
            self.token = details["token"]
            self.inbox = Path(details["inbox"]) / "seed"
            self.inbox.mkdir()
            (self.inbox / "sample").write_bytes(b"evidence")
            self.version = jobs.import_tree("example", "asset", "seed", "import")["version_id"]
            jobs.db.commit()

    def test_round_trip_is_independent_rebased_paused_and_verified(self):
        with closing(Jobs(self.source)) as jobs:
            jobs.confirm(jobs.preview({"auto_quarantine": True})["preview_id"])
            jobs.confirm(jobs.preview({"auto_quarantine": True}, "example")["preview_id"])
            before = jobs.config()["revision"]
            view = jobs.materialize("example", self.version, "view", True)
            jobs.db.commit()
            run = jobs.begin("example", "run", 8192, [self.version])
            jobs.db.commit()
            jobs.finish("example", run["run_id"])
            jobs.db.commit()
        (Path(view["path"]) / "sample").write_bytes(b"modified sample")
        old = scan(self.source)
        receipt = backup(self.source, self.snapshot)
        self.assertEqual(scan(self.source), old)
        self.assertFalse((self.snapshot / "payload" / ".hbdata-v1").exists())
        self.assertEqual(stat.S_IMODE(self.snapshot.stat().st_mode), 0o700)
        (self.inbox / "sample").write_bytes(b"new content")
        copy = scan(self.snapshot)
        restore(self.snapshot, self.target, receipt["sha256"])
        self.assertEqual(scan(self.snapshot), copy)
        self.assertEqual(stat.S_IMODE(self.target.stat().st_mode), 0o700)
        self.assertEqual(
            (self.target / "admin.token").read_bytes(), (self.source / "admin.token").read_bytes()
        )
        self.assertNotEqual(
            (self.target / "admin.token").stat().st_ino, (self.source / "admin.token").stat().st_ino
        )
        self.assertEqual(
            (self.target / self.inbox.relative_to(self.source) / "sample").read_bytes(), b"evidence"
        )
        with closing(Jobs(self.target)) as jobs:
            self.assertEqual(jobs.authenticate(self.token), "example")
            self.assertTrue(jobs.config()["paused"])
            self.assertFalse(jobs.effective("example")["auto_quarantine"])
            self.assertGreater(jobs.config()["revision"], before)
            self.assertTrue(jobs.verify("example", self.version)["verified"])
            new_view = jobs.materialize("example", self.version, "view", True)
            new_run = json.loads(jobs.scalar("SELECT reply FROM intents WHERE request_id='run'"))
            self.assertTrue(Path(new_view["path"]).is_relative_to(self.target))
            self.assertEqual((Path(new_view["path"]) / "sample").read_bytes(), b"modified sample")
            self.assertEqual(jobs.scalar("SELECT bytes FROM views"), len(b"modified sample"))
            self.assertTrue(Path(new_run["inputs"][self.version]).is_relative_to(self.target))
            self.assertTrue(Path(new_run["work"]).is_dir())
            self.assertEqual(jobs.scalar("SELECT status FROM runs"), "succeeded")
            self.assertEqual(jobs.scalar("PRAGMA integrity_check"), "ok")
        self.assertEqual((self.inbox / "sample").read_bytes(), b"new content")

    def test_exclusive_lock(self):
        with closing(Jobs(self.source)), self.assertRaises(RecoveryError):
            backup(self.source, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_running_or_unknown_work(self):
        with closing(Jobs(self.source)) as jobs:
            jobs.begin("example", "run", 4096)
            jobs.db.commit()
        with self.assertRaises(RecoveryError):
            backup(self.source, self.snapshot)
        with closing(Jobs(self.source)) as jobs:
            self.assertEqual(jobs.scalar("SELECT status FROM runs"), "unknown")
        with self.assertRaises(RecoveryError):
            backup(self.source, self.snapshot)

    def test_only_empty_new_sibling_allowed(self):
        with self.assertRaises(StorageError):
            backup(self.source, self.source / "child")
        self.snapshot.mkdir()
        with self.assertRaises(RecoveryError):
            backup(self.source, self.snapshot)
        with self.assertRaises(RecoveryError):
            backup(self.snapshot, self.target)

    def test_symlinked_source_or_target_rejected(self):
        alias = self.root / "alias"
        alias.symlink_to(self.source)
        with self.assertRaises((StorageError, OSError)):
            backup(alias, self.snapshot)
        with self.assertRaises((StorageError, OSError)):
            backup(self.source, alias / "child")
        (self.inbox / "bad").symlink_to(self.source / "catalog.sqlite")
        with self.assertRaises(StorageError):
            backup(self.source, self.snapshot)

    def test_wrong_checksum_changed_backup_and_existing_target(self):
        backup(self.source, self.snapshot)
        with self.assertRaises(RecoveryError):
            restore(self.snapshot, self.target, "0" * 64)
        with self.assertRaises(RecoveryError):
            restore(self.snapshot, self.source)
        (self.snapshot / "payload" / "admin.token").write_bytes(b"x" * 43)
        with self.assertRaises(RecoveryError):
            restore(self.snapshot, self.target)
        self.assertFalse(self.target.exists())

    def test_space_check_before_any_directory_is_created(self):
        with (
            patch("hbdata.backup.shutil.disk_usage", return_value=SimpleNamespace(free=0)),
            self.assertRaises(RecoveryError),
        ):
            backup(self.source, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_missing_view_stops_snapshot(self):
        with closing(Jobs(self.source)) as jobs:
            jobs.materialize("example", self.version, "view")
            jobs.db.commit()
            jobs.sql("UPDATE views SET path=?", str(self.source / "views" / "lost"))
        with self.assertRaises(RecoveryError):
            backup(self.source, self.snapshot)

    def test_corrupt_catalog(self):
        (self.source / "catalog.sqlite").write_bytes(b"invalid catalog")
        with self.assertRaises((sqlite3.DatabaseError, RecoveryError)):
            backup(self.source, self.snapshot)
        self.assertFalse(self.snapshot.exists())

    def test_corrupt_asset(self):
        path = self.source / "manifests" / self.version
        path.write_bytes(b"invalid manifest")
        with self.assertRaises(RecoveryError):
            backup(self.source, self.snapshot)

    def test_failed_restore_has_no_service_marker(self):
        backup(self.source, self.snapshot)
        with (
            patch("hbdata.backup._write", side_effect=OSError("simulated disk failure")),
            self.assertRaises(OSError),
        ):
            restore(self.snapshot, self.target)
        self.assertTrue(self.target.exists())
        self.assertFalse((self.target / ".hbdata-v1").exists())
        with self.assertRaises(RecoveryError):
            restore(self.snapshot, self.target)
