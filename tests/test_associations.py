"""Synthetic association fixtures are retained in .lab for review."""

from pathlib import Path
from uuid import uuid4

import pytest

from hbdata.associations import associate


class Sample:
    def __init__(self):
        lab = Path(__file__).resolve().parents[1] / ".lab"
        assert not lab.is_symlink()
        self.home = lab / f"assoc-{uuid4().hex}"
        self.home.mkdir(parents=True, mode=0o700)
        self.projects = []

    def folder(self, path):
        dest = self.home / path
        dest.mkdir(parents=True, mode=0o700, exist_ok=True)
        return dest

    def project(self, path, pid):
        root = self.folder(path)
        self.projects.append({"path": str(root), "name": root.name, "id": pid})
        return root

    def collect(self):
        records = associate(self.home, self.projects)["roots"]
        assert len({r["path"] for r in records}) == len(records)
        assert all(Path(r["path"]).is_absolute() and r["basis"] for r in records)
        return {r["path"].removeprefix(str(self.home) + "/"): r for r in records}


@pytest.fixture
def sample():
    return Sample()


def test_documented_roots_and_private_records(sample):
    sample.project("projects/alpha_research", "research-id")
    sample.project("projects/alpha-unified", "unified-id")
    sample.project("projects/hbdaily", "daily-id")
    for name in (
        "alpha-research-next",
        "alpha-research-backups",
        "alpha-research-before.1234",
        "alpha-research-delivery.A2378",
        "alpha-unification",
        "hbdaily",
        "alpha-research-manual",
    ):
        sample.folder(".local/share/" + name)
    sample.folder("HBDaily 知识库")
    records = sample.collect()
    assert len(records) == 7
    assert {item["project_id"] for item in records.values() if "alpha-research" in item["path"]} == {
        "research-id"
    }
    assert records[".local/share/alpha-unification"]["project_id"] == "unified-id"
    assert records[".local/share/hbdaily"]["project_id"] == "daily-id"
    assert records["HBDaily 知识库"]["kind"] == "reference"


def test_data_tree_aliases_charged_once(sample):
    robot = sample.project("projects/alpha_robot", "robot-ID")
    cache = sample.folder("datasets/arobot-cache/cache")
    archive = sample.folder("datasets/arobot-cache/arobot/evaluation/__cache__")
    (robot / "cache").symlink_to(cache)
    evaluation = sample.folder("projects/alpha_robot/arobot/evaluation")
    (evaluation / "__cache__").symlink_to(archive)
    records = sample.collect()
    assert records["datasets/arobot-cache"]["project_id"] == "robot-ID"
    assert [r["kind"] for r in records.values()] == ["external", "reference", "reference"]


def test_shared_links_and_relative_paths(sample):
    a = sample.project("projects/one", "a")
    b = sample.project("projects/two", "b")
    target = sample.folder("datasets/both")
    (a / "data").symlink_to("../../datasets/both")
    (b / "samples").symlink_to(target)
    records = sample.collect()
    assert len(records) == 1
    shared = records["datasets/both"]
    assert shared["owners"] == ["a", "b"]
    assert shared["kind"] == "shared" and shared["project_id"] is None


def test_nested_projects_use_innermost_owner(sample):
    sample.project("projects/container", "parent")
    inner = sample.project("projects/container/inner", "inner")
    foreign = sample.project("projects/foreign", "other")
    shared = sample.folder("projects/foreign/samples")
    model = sample.folder("models/evaluator")
    (inner / "input").symlink_to(shared)
    (inner / "model").symlink_to(model)
    (inner / "peer").symlink_to(foreign)
    records = sample.collect()
    assert records["models/evaluator"]["project_id"] == "inner"
    assert records["projects/foreign/samples"]["owners"] == ["inner", "other"]
    assert records["projects/foreign"]["kind"] == "reference"
    assert "parent" not in {key for r in records.values() for key in r["owners"]}


def test_failed_paths_and_external_mounts_do_not_get_accessed(sample, monkeypatch):
    project = sample.project("projects/simulation", "job")
    (project / "datasets").symlink_to("/Volumes/External/Workspace/datasets")
    (project / "assets").symlink_to(sample.home / "models" / "missing")
    lstat = Path.lstat

    def local_only(path):
        assert not path.is_relative_to("/Volumes")
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", local_only)
    records = sample.collect()
    assert len(records) == 2
    assert all(r["kind"] == "offline" and r["project_id"] == "job" for r in records.values())


def test_ambiguous_names_never_charge_first_match(sample):
    sample.project("projects/mark-one", "a")
    sample.project("research/Mark_One", "b")
    sample.folder(".cache/mark-one")
    sample.folder("datasets/other")
    records = sample.collect()
    assert records[".cache/mark-one"]["owners"] == ["a", "b"]
    assert records[".cache/mark-one"]["kind"] == "shared"
    assert records[".cache/mark-one"]["project_id"] is None
    assert records["datasets/other"]["kind"] == "unassigned"


def test_tool_roots_are_never_charged_to_project(sample):
    p = sample.project("projects/tool", "tool")
    (p / "uv.lock").touch()
    sample.project("projects/uv", "collision")
    sample.folder("projects/tool/third_party/openpi")
    for path in (
        ".cache/uv",
        ".local/share/uv/credentials",
        ".local/share/uv/python",
        ".cache/huggingface/hub",
        ".cache/openpi",
        ".cache/huggingface/tokens",
        "Library/Caches/pip",
        "Library/Application Support/Chrome",
        ".ssh/session",
    ):
        sample.folder(path)
    records = sample.collect()
    assert len(records) == 5
    assert all(r["kind"] == "shared" and r["project_id"] is None for r in records.values())
    assert records[".cache/uv"]["owners"] == ["tool"]
    assert records[".cache/openpi"]["owners"] == ["tool"]


def test_hidden_or_external_aliases_are_not_followed(sample):
    project = sample.project("projects/only", "p")
    personal = sample.folder("private/docs")
    credentials = sample.folder(".ssh")
    (project / "foo").symlink_to(personal)
    (project / "bar").symlink_to(credentials)
    (project / "baz").symlink_to("/opt/data")
    (sample.home / "models").symlink_to(personal)
    (project / "models").symlink_to(sample.home / "models" / "outside")
    (sample.folder("projects/only/.lab") / "cache").symlink_to("/Volumes/NoAccess")
    records = sample.collect()
    assert len(records) == 1
    assert records["models/outside"]["kind"] == "offline"
    assert associate(sample.home, sample.projects)["warnings"]


def test_same_name_worktree_does_not_claim_controller_data(sample):
    sample.project("projects/alpha_research", "primary")
    sample.project("research/alpha_research", "other")
    sample.folder(".local/share/alpha-research-next")
    roots = sample.collect()
    assert roots[".local/share/alpha-research-next"]["project_id"] == "primary"


def test_hidden_credentials_and_cache_ignored(sample):
    sample.project("projects/credentials", "cred")
    sample.folder(".cache/credentials")
    sample.folder("datasets/.private")
    sample.folder("models/secrets")
    assert not sample.collect()


def test_scanning_changes_no_existing_files(sample):
    project = sample.project("projects/run-one", "primary")
    target = sample.folder("Library/Caches/RUN_ONE")
    (project / "cache").symlink_to(target)
    (target / "payload").write_text("example")

    def state():
        return {
            str(p): (p.lstat().st_size, p.lstat().st_mtime_ns, p.lstat().st_ino)
            for p in sample.home.rglob("*")
        }

    initial = state()
    first = sample.collect()
    assert first == sample.collect()
    assert first["Library/Caches/RUN_ONE"]["project_id"] == "primary"
    assert initial == state()


def test_upgrade_backup_split_and_monitor_location(sample):
    from hbdata.usage import partitions

    sample.project("projects/alpha_research", "controller")
    sample.project("projects/alpha_ft", "ft")
    sample.project("projects/hbdata", "observer")
    parent = sample.folder(".local/share/alpha-research-backups")
    ft = sample.folder(".local/share/alpha-research-backups/upgrade-20261222.abc/alpha_ft")
    sample.folder(".local/share/alpha-research-backups/upgrade-20261222.abc/controller-pre-upgrade")
    sample.folder("Library/Application Support/.hbdata-observer")
    records = sample.collect()
    assert len(records) == 2
    assert records[".local/share/alpha-research-backups"]["project_id"] == "controller"
    assert records[str(ft.relative_to(sample.home))]["project_id"] == "ft"
    boundaries = partitions({r["path"]: r for r in records.values()})
    assert boundaries[str(parent)] == {str(ft)}
