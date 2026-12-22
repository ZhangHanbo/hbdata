"""Use only isolated synthetic files. Retain each fixture for inspection."""

from __future__ import annotations

import copy
import hashlib
import os
import stat
import sys
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from hbdata import storage as st


class StorageTests(unittest.TestCase):
    def setUp(self):
        lab = Path(__file__).resolve().parents[1] / ".lab"
        self.assertFalse(lab.is_symlink())
        self.root = lab / f"storage-{uuid4().hex}"
        self.source = self.root / "inbox"
        self.source.mkdir(mode=0o700, parents=True)
        self.store = self.root / "objects"
        self.view = self.root / "view"
        self.first = self.source / "input.bin"
        self.first.write_bytes(b"first")
        self.manifest = st.scan(self.source)
        self.digest = self.manifest["files"][0]["sha256"]
        self.obj = st.object_path(self.store, self.digest)

    def ingest(self):
        st.ingest(self.source, self.store, self.manifest)

    def test_empty_directories_same_content_different_modes_and_immutable_versions(self):
        (self.source / "nested").mkdir()
        (self.source / "nested" / "empty").mkdir()
        source2 = self.source / "nested" / "样本"
        source2.write_bytes(self.first.read_bytes())
        source2.chmod(0o700)
        (self.source / "zero").write_bytes(b"")
        self.manifest = st.scan(self.source)
        self.assertEqual(self.manifest, st.scan(self.source))
        self.assertEqual(self.manifest["bytes"], 10)
        self.ingest()
        inode = self.obj.stat().st_ino
        self.ingest()
        self.assertEqual(self.obj.stat().st_ino, inode)
        self.assertEqual(stat.S_IMODE(self.obj.stat().st_mode), 0o400)
        self.assertEqual(sum(1 for _ in self.store.glob("*/*")), 2)
        st.verify(self.store, self.manifest)
        copied = st.materialize(self.store, self.manifest, self.view, clone=False)
        self.assertEqual(copied, 10)
        self.assertEqual(st.scan(self.view), self.manifest)
        self.assertEqual(stat.S_IMODE((self.view / "nested" / "样本").stat().st_mode), 0o500)
        self.assertEqual(stat.S_IMODE(self.view.stat().st_mode), 0o500)
        self.assertTrue((self.view / "nested" / "empty").is_dir())

    def test_empty_tree(self):
        other = self.root / "empty"
        other.mkdir()
        manifest = st.scan(other)
        st.ingest(other, self.store, manifest)
        st.verify(self.store, manifest)
        self.assertEqual(st.materialize(self.store, manifest, self.view), 0)
        self.assertEqual(st.scan(self.view), manifest)

    def test_remainder_after_streaming_multiple_chunks(self):
        payload = hashlib.shake_256(b"test").digest(2 * 1024 * 1024 + 17)
        self.first.write_bytes(payload)
        self.manifest = st.scan(self.source)
        self.ingest()
        self.assertEqual(
            st.materialize(self.store, self.manifest, self.view, clone=False), len(payload)
        )
        self.assertEqual(st.scan(self.view), self.manifest)

    def test_changed_source_same_size(self):
        self.first.write_bytes(b"other")
        with self.assertRaises(st.StorageError):
            self.ingest()
        self.assertFalse(self.obj.exists())
        self.assertTrue(list(self.store.glob("*/.pending-*")))
        self.first.write_bytes(b"first")
        self.ingest()
        self.first.write_bytes(b"third")
        with self.assertRaises(st.StorageError):
            self.ingest()
        st.verify(self.store, self.manifest)

    def test_tree_membership_changes(self):
        (self.source / "newdir").mkdir()
        with self.assertRaises(st.StorageError):
            self.ingest()

    def test_changed_source_during_read(self):
        original = st._hash

        def change_during_read(*args, **kwargs):
            value = original(*args, **kwargs)
            self.first.write_bytes(b"changed size")
            return value

        with patch.object(st, "_hash", change_during_read), self.assertRaises(st.StorageError):
            st.scan(self.source)

    def test_interrupted_before_publish_retains_uncommitted_stage(self):
        with (
            patch.object(st, "_publish", side_effect=OSError("interrupted")),
            self.assertRaises(st.StorageError),
        ):
            self.ingest()
        self.assertFalse(self.obj.exists())
        (pending,) = self.store.glob("*/.pending-*")
        self.assertEqual(pending.read_bytes(), self.first.read_bytes())
        self.ingest()
        st.verify(self.store, self.manifest)
        self.assertTrue(pending.exists())

    def test_interrupted_after_publish_allows_idempotent_retry(self):
        original = st._publish

        def interrupted(*args):
            original(*args)
            raise OSError("interrupted")

        with patch.object(st, "_publish", interrupted), self.assertRaises(st.StorageError):
            self.ingest()
        inode = self.obj.stat().st_ino
        self.ingest()
        self.assertEqual(self.obj.stat().st_ino, inode)
        st.verify(self.store, self.manifest)

    def test_racing_writer_cannot_be_overwritten(self):
        original = st._publish

        def racing_writer(*args):
            with self.obj.open("xb") as other:
                other.write(b"other")
            self.obj.chmod(0o400)
            original(*args)

        with patch.object(st, "_publish", racing_writer), self.assertRaises(st.StorageError):
            self.ingest()
        self.assertEqual(self.obj.read_bytes(), b"other")

    def test_input_and_output_roots_cannot_overlap_store(self):
        with self.assertRaises(st.StorageError):
            st.ingest(self.source, self.source / "new", self.manifest)
        self.assertFalse((self.source / "new").exists())
        self.ingest()
        with self.assertRaises(st.StorageError):
            st.materialize(self.store, self.manifest, self.store / "new")

    def test_detect_corrupt_content_without_repairing_or_overwriting_it(self):
        self.ingest()
        self.obj.chmod(0o600)
        self.obj.write_bytes(b"other")
        self.obj.chmod(0o400)
        with self.assertRaises(st.StorageError):
            st.verify(self.store, self.manifest)
        with self.assertRaises(st.StorageError):
            self.ingest()
        with self.assertRaises(st.StorageError):
            st.materialize(self.store, self.manifest, self.view)
        self.assertEqual(self.obj.read_bytes(), b"other")

    def test_refuse_non_regulars_symlink_roots_and_hard_links(self):
        for name in ["fifo", "file-link", "hard", "subdir"]:
            case = self.root / name
            case.mkdir()
            path = case / "test"
            if name == "fifo":
                os.mkfifo(path)
            elif name == "hard":
                os.link(self.first, path)
            else:
                path.symlink_to(self.first if name == "file-link" else self.source)
            with self.assertRaises(st.StorageError):
                st.scan(case)
        link = self.root / "root-link"
        link.symlink_to(self.source)
        with self.assertRaises(st.StorageError):
            st.scan(link)

    def test_refuse_store_or_parent_link(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.store.mkdir()
        (self.store / self.digest[:2]).symlink_to(elsewhere)
        with self.assertRaises(st.StorageError):
            self.ingest()
        alias = self.root / "alias"
        alias.symlink_to(elsewhere)
        with self.assertRaises(st.StorageError):
            st.materialize(self.store, self.manifest, alias / "view")
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_no_overwrite(self):
        self.ingest()
        self.view.mkdir()
        other = self.view / "input.bin"
        other.write_bytes(b"untouched")
        with self.assertRaises(st.StorageError):
            st.materialize(self.store, self.manifest, self.view)
        self.assertEqual(other.read_bytes(), b"untouched")

    def test_reject_ambiguous_or_escape_paths_even_if_rehashed(self):
        self.ingest()
        entry = self.manifest["files"][0]
        for path in ("../child", "child/../../root", "/abs", ".", "..", "A:b", "a\\b", "a\x00b"):
            manifest = st._manifest([], [dict(entry, path=path)])
            with self.subTest(path=path), self.assertRaises(st.StorageError):
                st.materialize(self.store, manifest, self.view)
        for a, b in (("a", "A"), ("é", "e\u0301"), ("a", "a")):
            manifest = st._manifest([], [dict(entry, path=a), dict(entry, path=b)])
            with self.assertRaises(st.StorageError):
                st.verify(self.store, manifest)
        self.assertFalse(self.view.exists())
        with self.assertRaises(st.StorageError):
            st.object_path(self.store, "../" + "0" * 61)

    def test_invalid_manifest(self):
        self.ingest()
        invalid = copy.deepcopy(self.manifest)
        invalid["files"][0]["size"] += 1
        for bad in (invalid, {**self.manifest, "digest": "0" * 64}, None, {"schema": 16}, []):
            with self.assertRaises(st.StorageError):
                st.verify(self.store, bad)

    def test_fallback_accounting_and_rejection_when_not_reserved(self):
        self.ingest()
        with patch.object(st, "_clone", return_value=False):
            with self.assertRaises(st.StorageError):
                st.materialize(self.store, self.manifest, self.view, allow_fallback=False)
            self.assertEqual(list(self.view.iterdir()), [])
            other = self.root / "other"
            self.assertEqual(st.materialize(self.store, self.manifest, other), 5)
            self.assertEqual(st.scan(other), self.manifest)

    @unittest.skipUnless(sys.platform == "darwin", "requires APFS clonefile")
    def test_apfs_writable_clone_is_isolated(self):
        self.ingest()
        copied = st.materialize(
            self.store, self.manifest, self.view, writable=True, allow_fallback=False
        )
        self.assertEqual(copied, 0)
        clone = self.view / "input.bin"
        self.assertNotEqual(clone.stat().st_ino, self.obj.stat().st_ino)
        self.assertEqual(st.scan(self.view), self.manifest)
        clone.write_bytes(b"changed")
        self.assertEqual(self.obj.read_bytes(), b"first")
        st.verify(self.store, self.manifest)
        self.assertNotEqual(st.scan(self.view)["digest"], self.manifest["digest"])
