"""Metadata-only project discovery in isolated, retained synthetic homes."""

import json
import os
import unittest
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from hbdata import discovery


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        lab = Path(__file__).resolve().parents[1] / ".lab"
        self.assertFalse(lab.is_symlink())
        self.home = lab / f"discovery-{uuid4().hex}"
        self.home.mkdir(parents=True, mode=0o700)

    def root(self, relative, marker=None):
        path = self.home / relative
        path.mkdir(exist_ok=True, parents=True)
        if marker:
            if marker == ".git":
                (path / marker).mkdir()
            else:
                with (path / marker).open("x") as output:
                    output.write("synthetic fixture")
        return path

    def roots(self):
        result = discovery.discover(self.home)
        json.dumps(result, ensure_ascii=False).encode()
        self.assertFalse(result["warnings"])
        owners = result["projects"]
        self.assertEqual(len(owners), len({item["id"] for item in owners}))
        for item in owners:
            self.assertRegex(item["id"], r"^[A-Za-z0-9_-]{1,95}$")
        return {str(Path(item["path"]).relative_to(self.home)): item for item in owners}

    def test_project_libraries_and_parent_boundaries(self):
        expected = {
            "projects/empty": None,
            "projects/vendor": ".git",
            "projects/collection": None,
            "projects/collection/sub": ".git",
            "projects/collection/sub/inner/more": ".git",
            "projects/collection/.github": ".git",
            "papers/工作论文": "paper.tex",
            "research/papers": "test.ipynb",
            "Documents/Work/helper": "package.json",
            "Desktop/notes": "README.md",
            "Downloads/experiment": "train.py",
            "my-source": "pyproject.toml",
        }
        for name, marker in expected.items():
            self.root(name, marker)
        self.root("Desktop/notes", "main.swift")
        roots = self.roots()
        self.assertEqual(set(roots), set(expected))
        self.assertEqual(
            roots["projects/collection/sub/inner/more"]["parent_id"],
            roots["projects/collection/sub"]["id"],
        )
        self.assertEqual(
            roots["projects/collection/sub"]["parent_id"], roots["projects/collection"]["id"]
        )

    def test_independent_same_names_and_repeated_discovery(self):
        self.root("projects/tool", ".git")
        self.root("research/tool", ".git")
        first = self.roots()
        self.assertEqual(self.roots(), first)
        self.assertNotEqual(first["projects/tool"]["id"], first["research/tool"]["id"])
        self.root("projects/tool", "extra.txt")
        self.assertEqual(self.roots(), first)

    def test_linked_worktree_and_submodules(self):
        self.root("projects/owner", ".git")
        other = self.root("projects/workspaces/owner")
        (other / ".git").write_text("gitdir: ../../owner/.git/worktrees/alternate\n")
        sub = self.root("projects/owner/embedded")
        (sub / ".git").write_text("gitdir: ../.git/modules/embedded\n")
        self.root("projects/owner/embedded/child", ".git")
        roots = self.roots()
        self.assertEqual(
            set(roots), {"projects/owner", "projects/workspaces", "projects/workspaces/owner"}
        )
        linked = roots["projects/workspaces/owner"]
        self.assertEqual(linked["related_id"], roots["projects/owner"]["id"])
        self.assertEqual(linked["parent_id"], roots["projects/workspaces"]["id"])
        self.assertEqual(linked["kind"], "worktree")

    def test_no_external_pointer_follow_or_hidden_credential_reads(self):
        linked = self.root("projects/linked")
        (linked / ".git").write_text("gitdir: /private/untracked-remote/.git/worktrees/user\n")
        self.root(".ssh/hidden", ".git")
        self.root("projects/normal", ".git")
        link = self.home / "projects" / "alias"
        link.symlink_to(self.home / ".ssh")
        (linked / "loop").symlink_to(self.home, target_is_directory=True)
        result = discovery.discover(self.home)
        self.assertEqual({p["name"] for p in result["projects"]}, {"linked", "normal"})
        self.assertTrue(result["warnings"])
        self.assertNotIn("untracked-remote", json.dumps(result))
        self.assertEqual(discovery.discover(link)["projects"], [])

    def test_ignores_packages_snapshots_cloud_and_external_storage(self):
        for path in (
            "projects/team/node_modules/worktree",
            "projects/team/.venv/subproject",
            "projects/team/outputs/clone",
            "projects/team/third_party/sdk",
            "projects/team/vendor/pkg",
            "projects/team/.lab/synthetic",
            "Documents/Codex/fake",
            "Library/Caches/code",
            "OneDrive - Team/private",
            "Desktop/X.app/Resources",
            "HBDaily 知识库/private",
            "models/weights",
            "datasets/lfs",
            "Downloads/demo_files",
        ):
            self.root(path, ".git")
        self.root("projects/team/frontend", "package.json")
        self.root("venv", "pyvenv.cfg")
        self.root("venv/inner", ".git")
        self.assertEqual(set(self.roots()), {"projects/team"})

    def test_repository_collections_and_unknown_roots(self):
        self.root("collection", "README.md")
        self.root("collection/one/forum", ".git")
        self.root("collection/two/docs", ".git")
        self.root("scripts", "first.py")
        self.root("scripts", "second.py")
        self.root("personal", "notes.txt")
        roots = self.roots()
        self.assertEqual(len(roots), 4)
        self.assertEqual(roots["collection/one/forum"]["parent_id"], roots["collection"]["id"])

    def test_incomplete_scans_do_not_report_empty_success(self):
        self.root("projects/demo", ".git")
        with patch.object(discovery, "_MAX_DIRS", 1):
            self.assertTrue(discovery.discover(self.home)["warnings"])
        with patch.object(discovery, "_MAX_ENTRIES", 1):
            self.assertTrue(discovery.discover(self.home)["warnings"])
        self.assertTrue(discovery.discover(self.home / "missing")["warnings"])
        real_open = os.open

        def restricted(path, *args, **kwargs):
            if path == "demo":
                raise PermissionError
            return real_open(path, *args, **kwargs)

        with patch.object(os, "open", side_effect=restricted):
            result = discovery.discover(self.home)
            self.assertTrue(result["warnings"])
            self.assertFalse(result["projects"])

    def test_never_executes_code_reads_sources_or_writes_markers(self):
        project = self.root("projects/example", ".git")
        (project / "setup.py").write_text("raise RuntimeError('must not execute')")
        os.mkfifo(project / "nonblocking")
        (project / "loop").symlink_to(project)
        before = {p: p.lstat().st_mtime_ns for p in project.iterdir()}
        with patch.object(os, "read", side_effect=AssertionError("unexpected file read")):
            self.assertIn("projects/example", self.roots())
        self.assertEqual(before, {p: p.lstat().st_mtime_ns for p in project.iterdir()})
