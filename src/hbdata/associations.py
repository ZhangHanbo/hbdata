"""Read-only attribution of known local developer data and worktree links.

Project identity is the discovery ID, never a folder name.  Mappings here are
evidence for the space monitor only.  They never authorize access or cleanup.
"""

from __future__ import annotations

import os
import re
import stat
import sys
import unicodedata
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import Path

from .scan_limits import Exhausted
from .usage import open_dir

# Tools write to these roots independently of the project invoking them.
# Keep secrets and configuration in sibling locations out of scope.
_SHARED = {
    "anaconda3": "Anaconda 解释器与环境",
    "miniconda3": "Miniconda 解释器与环境",
    "miniforge3": "Miniforge 解释器与环境",
    ".cache/uv": "uv 依赖缓存",
    ".local/share/uv/python": "uv Python 解释器",
    ".local/share/uv/tools": "uv 工具环境",
    ".cache/pip": "pip 缓存",
    ".cache/pre-commit": "pre-commit 环境",
    ".cache/gem": "Ruby 依赖缓存",
    ".cache/huggingface/hub": "Hugging Face 模型",
    ".cache/huggingface/datasets": "Hugging Face 数据集",
    ".cache/huggingface/xet": "Hugging Face 分片",
    ".cache/openpi": "OpenPI 资源",
    ".cache/cap-harness": "CAP Harness 缓存",
    ".cache/torch": "PyTorch 缓存",
    ".cache/codex-runtimes": "Codex 运行环境",
    ".maniskill/data": "ManiSkill 仿真资源",
    ".npm/_cacache": "npm 依赖缓存",
    ".npm/_npx": "npx 环境",
    ".conda/pkgs": "Conda 包缓存",
    ".conda/envs": "Conda 环境",
    "Library/Caches/ms-playwright": "Playwright 浏览器引擎",
    "Library/Caches/ms-playwright-go": "Playwright Go 浏览器引擎",
    "Library/Caches/conda": "Conda 缓存",
    "Library/Caches/pip": "pip 缓存",
    "Library/Caches/pypoetry": "Poetry 缓存",
    "Library/Caches/uv": "uv 依赖缓存",
}
# Only mark a consumer when it declares a corresponding local tool/package.
_CONSUMERS = {
    ".cache/cap-harness": ("src/cap_harness",),
    ".cache/openpi": ("src/openpi", "packages/openpi-client", "third_party/openpi"),
    ".maniskill/data": ("alpha_gym/simulations/maniskill_replay",),
    ".cache/uv": ("uv.lock",),
    ".npm/_cacache": ("package-lock.json", "web/package-lock.json"),
}
# Explicitly documented storage outside the repository.
_ALIASES = {
    ".local/share/alpha-research-next": ("alpha_research", "控制器默认数据根"),
    ".local/share/alpha-research-backups": ("alpha_research", "控制器备份目录"),
    ".local/share/alpha-unification": ("alpha-unified", "仓库说明指定的构建与部署目录"),
    ".local/share/hbdaily": ("hbdaily", "运行时默认数据根"),
    ".alpha_gym/cache": ("alpha_gym", "仿真资产默认缓存"),
    "datasets/arobot-cache": ("alpha_robot", "配套的标定与评估数据集"),
}
_CONVENTIONS = (".local/share", ".cache", "Library/Caches", "Library/Application Support")
DATA_CONTAINERS = ("datasets", "models")
if sys.platform.startswith("linux"):
    DATA_CONTAINERS += ("data", "release-staging", "refactor-backups")
_SKIP = {
    "venv",
    "env",
    "node_modules",
    "site-packages",
    "vendor",
    "third_party",
    "target",
    "build",
    "dist",
    "outputs",
    "runs",
    "logs",
    "results",
    "__pycache__",
    "cache",
    "data",
    "datasets",
    "models",
    "assets",
    "checkpoints",
    "deps",
    "backups",
    "snapshots",
    "artifacts",
    "fixtures",
}
_PRIVATE = {
    "passwords",
    "tokens",
    "credentials",
    "secrets",
    "keychains",
    "private",
    "cookies",
    "chrome",
    "chromium",
    "safari",
    "firefox",
    "brave",
    "onedrive",
    "icloud",
    "dropbox",
    "cloudstorage",
    "mobile documents",
    "library",
    "node_modules",
    "__pycache__",
    "profiles",
    "password",
    "cookie",
    "secret",
    "token",
    "sessions",
    "ssh",
    "claude",
    "openai",
    "code",
}
_TOOL_NAMES = {p.split("/")[1] for p in _SHARED if p.startswith(".cache/")} | {"uv"}
_HIDDEN = getattr(stat, "SF_DATALESS", 0x40000000)


def _name(value: str) -> str:
    return re.sub(r"[\s._-]+", "-", unicodedata.normalize("NFC", value).casefold())


def _public(value: str) -> bool:
    return (
        not value.startswith(".")
        and value.casefold() not in _PRIVATE
        and all(c.isprintable() for c in value)
    )


def _directory(home: Path, path: Path) -> str:
    """Inspect each path component without resolving or following a link."""
    if not path.is_relative_to(home) or ".." in path.parts:
        return "outside"
    p = home
    try:
        dev = home.lstat().st_dev
        for part in path.relative_to(home).parts:
            p = p / part
            info = p.lstat()
            if info.st_dev != dev or getattr(info, "st_flags", 0) & _HIDDEN:
                return "offline"
            if stat.S_ISLNK(info.st_mode):
                return "link"
            if not stat.S_ISDIR(info.st_mode):
                return "file"
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "offline"
    return "dir"


@contextmanager
def _entries(folder: Path, guard=None):
    fd = open_dir(folder)
    try:
        with os.scandir(fd) as entries:

            def bounded():
                for entry in entries:
                    guard.step()
                    yield entry

            yield fd, entries if guard is None else bounded()
    finally:
        os.close(fd)


def tool_roots(home: Path, *, guard=None) -> dict[str, str]:
    """Detect installed tools by layout, not by generic source names like 'go'."""
    roots = {}
    if _directory(home, home / "go/pkg/mod") == "dir":
        roots["go/pkg/mod"] = "Go 模块缓存"
    if all(_directory(home, home / "gems" / name) == "dir" for name in ("gems", "specifications")):
        roots["gems"] = "RubyGems 依赖与缓存"
    if _directory(home, home / "catkin_ws/src") == "dir":
        for name in ("build", "devel"):
            if _directory(home, home / "catkin_ws" / name) == "dir":
                roots[f"catkin_ws/{name}"] = "Catkin 工作区 · " + name
    with _entries(home, guard) as (_, entries):
        for entry in entries:
            if re.fullmatch(r"cap-providers-[A-Za-z0-9_-]+", entry.name) and all(
                _directory(home, home / entry.name / name) == "dir"
                for name in ("uv-cache", "wheelhouse")
            ):
                roots[entry.name] = "CAP 运行环境与依赖缓存"
    return roots


def _project_links(home: Path, path: Path, roots: set[Path], guard=None):
    """Bound the association pass; the volume scanner handles full accounting."""
    if _directory(home, path) != "dir":
        return
    queue = deque([(path, 0)])
    visited = seen = 0
    while queue and visited < 192:
        folder, depth = queue.popleft()
        visited += 1
        try:
            with _entries(folder, guard) as (fd, entries):
                for entry in entries:
                    seen += 1
                    if seen > 8192:
                        if guard:
                            raise Exhausted("工程关联搜索条目超限")
                        return
                    if not _public(entry.name) and not (entry.name == ".cache" and entry.is_symlink()):
                        continue
                    if entry.is_symlink():
                        target = os.readlink(entry.name, dir_fd=fd)
                        if all(c.isprintable() for c in target):
                            yield folder / entry.name, Path(os.path.normpath(folder / target))
                    elif (
                        depth < 2
                        and entry.name.casefold() not in _SKIP
                        and entry.is_dir(follow_symlinks=False)
                    ):
                        child = folder / entry.name
                        if child not in roots and _directory(home, child) == "dir":
                            queue.append((child, depth + 1))
        except InterruptedError:
            raise
        except OSError:
            if guard:
                raise Exhausted("工程关联目录不可读") from None
            continue
    if queue and guard:
        raise Exhausted("工程关联搜索目录超限")


def associate(home: Path, projects: list[dict], *, guard=None) -> dict:
    """Return de-duplicated directory claims, unbilled references and coverage notices."""
    home = Path(os.path.abspath(home))
    warnings = []
    incomplete = set()
    if home.is_symlink() or not home.is_dir():
        return {"roots": [], "warnings": ["本机主目录不可用，未识别外部数据。"]}
    paths = {Path(p["path"]): p["id"] for p in projects}
    names = defaultdict(set)
    for p, key in paths.items():
        names[_name(p.name)].add(key)
    claims: dict[Path, dict] = {}
    links: dict[Path, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))

    def emit(path, owners, kind, basis, label=None):
        owners = sorted(set(owners))
        if kind == "external" and len(owners) != 1:
            kind = "shared" if owners else "unassigned"
        if guard and len(claims) >= guard.limits.roots:
            raise Exhausted("关联目录数量超限")
        claims[path] = {
            "path": str(path),
            "project_id": owners[0]
            if len(owners) == 1 and kind in {"external", "offline", "reference"}
            else None,
            "kind": kind,
            "owners": owners,
            "basis": basis,
            "label": label or path.name,
        }

    def owner_of(path):
        return next((paths[k] for k in (path, *path.parents) if k in paths), None)

    def match(value):
        designated = paths.get(home / "projects" / value)
        return {designated} if designated else names.get(_name(value), set())

    def consider(path, owners, kind, basis, label=None):
        if owner_of(path):
            return
        state = _directory(home, path)
        if state == "dir":
            emit(path, owners, kind, basis, label)
        elif state in {"offline", "link"}:
            emit(path, owners, "offline", "路径不可核实或含链接，未扫描", label)

    for relative, label in (_SHARED | tool_roots(home, guard=guard)).items():
        if _directory(home, home / relative) == "missing":
            continue
        owners = set()
        for marker in _CONSUMERS.get(relative, ()):
            for path, key in paths.items():
                if guard:
                    guard.step()
                if _directory(home, path / marker) == (
                    "file" if marker.endswith((".lock", ".json")) else "dir"
                ):
                    owners.add(key)
        consider(home / relative, owners, "shared", "公共开发工具目录，按一份计量", label)

    for relative, (project, basis) in _ALIASES.items():
        consider(home / relative, match(project), "external", basis)

    # Controller upgrades also save a separate Alpha FT backup. Its explicit
    # child boundary is excluded from the parent by usage.partitions().
    backups = home / ".local/share/alpha-research-backups"
    if _directory(home, backups) == "dir":
        try:
            with _entries(backups, guard) as (_, entries):
                for entry in entries:
                    if re.fullmatch(r"upgrade-[A-Za-z0-9._-]+", entry.name):
                        folder = backups / entry.name
                        if _directory(home, folder) == "dir":
                            consider(
                                folder / "alpha_ft",
                                match("alpha_ft"),
                                "external",
                                "控制器升级包中的 Alpha FT 独立备份",
                            )
                    elif re.fullmatch(r"ft-preflight\.[A-Za-z0-9_-]+", entry.name):
                        consider(
                            backups / entry.name, match("alpha_ft"), "external", "Alpha FT 升级前检查"
                        )
        except InterruptedError:
            raise
        except OSError:
            warnings.append("控制器升级包的项目归属未核实。")

    for relative in (*_CONVENTIONS, *DATA_CONTAINERS):
        base = home / relative
        state = _directory(home, base)
        if state == "missing":
            continue
        if state != "dir":
            warnings.append(f"~/{relative} 不可直接访问，未跟随外部链接。")
            continue
        try:
            with _entries(base, guard) as (_, entries):
                for entry in entries:
                    value = entry.name
                    path = base / entry.name
                    if path in claims or not _public(value):
                        continue
                    if relative in {".cache", ".local/share"} and value.casefold() in _TOOL_NAMES:
                        continue
                    if relative == ".local/share" and re.fullmatch(
                        r"alpha-research-(?:before|delivery)\.[A-Za-z0-9_-]+", value
                    ):
                        consider(path, match("alpha_research"), "external", "控制器升级或交付目录")
                        continue
                    candidates = names.get(_name(value), set())
                    if len(candidates) == 1:
                        consider(path, candidates, "external", "名称与唯一项目匹配")
                    elif len(candidates) > 1:
                        consider(path, candidates, "shared", "存在同名项目，单列计量")
                    elif relative in DATA_CONTAINERS:
                        consider(path, [], "unassigned", "数据目录归属待核实")
        except InterruptedError:
            raise
        except OSError:
            warnings.append(f"~/{relative} 未完成目录匹配。")

    vault = home / "HBDaily 知识库"
    if match("hbdaily") and _directory(home, vault) == "dir" and not owner_of(vault):
        emit(vault, match("hbdaily"), "reference", "知识库包含个人笔记，只登记引用")

    roots = set(paths)
    for source, key in paths.items():
        if guard:
            guard.check()
        try:
            aliases = list(_project_links(home, source, roots, guard))
        except Exhausted as exc:
            # Local association limits only affect this project's eligibility.
            if guard and guard.account.entries > guard.max_entries:
                raise
            incomplete.add(key)
            warnings.append(f"{source.name} · {exc}")
            continue
        for alias, target in aliases:
            if guard and len(links) >= guard.limits.roots:
                raise Exhausted("关联目标数量超限")
            if target.is_relative_to(source):
                continue
            if target.is_relative_to("/Volumes"):
                if _name(alias.name) in {
                    "datasets",
                    "dataset",
                    "data",
                    "models",
                    "weights",
                    "assets",
                    "cache",
                    "checkpoints",
                    "outputs",
                }:
                    links[target][key].add(alias.name)
                continue
            if not target.is_relative_to(home):
                continue
            relative = target.relative_to(home).parts
            if len(relative) < 2:
                continue
            inside_data = relative[0] in DATA_CONTAINERS and all(_public(x) for x in relative[1:])
            known_root = next(
                (
                    p
                    for p in (target, *target.parents)
                    if p in claims and claims[p]["kind"] != "reference"
                ),
                None,
            )
            if known_root and any(not _public(part) for part in target.relative_to(known_root).parts):
                continue
            other = owner_of(target)
            if not (inside_data or known_root or other and other != key):
                continue
            if other and (not all(_public(x) for x in relative) or _directory(home, target) != "dir"):
                continue
            links[target][key].add(str(alias.relative_to(source)))

    for target, uses in sorted(links.items()):
        basis = "项目链接 " + "、".join(
            sorted({name for aliases in uses.values() for name in aliases})[:3]
        )
        if target.is_relative_to("/Volumes"):
            emit(target, uses, "offline", basis + "，外接卷待核验")
            continue
        state = _directory(home, target)
        if state == "file":
            continue
        if state != "dir":
            emit(target, uses, "offline", basis + "，目标不可直接访问")
            continue
        other = owner_of(target)
        if other:
            emit(target, {other, *uses}, "reference", basis + "，计入原项目")
            continue
        match_root = next(
            (
                p
                for p in (target, *target.parents)
                if p in claims and claims[p]["kind"] in {"external", "shared"}
            ),
            None,
        )
        if match_root:
            prior = claims[match_root]
            owners = set(prior["owners"]) | set(uses)
            kind = "shared" if prior["kind"] == "shared" or len(owners) > 1 else "external"
            reason = prior["basis"] + "，" + basis if match_root == target else prior["basis"]
            emit(match_root, owners, kind, reason, prior["label"])
            if match_root != target:
                emit(target, uses, "reference", basis + "，已计入 " + match_root.name)
        else:
            emit(target, uses, "external", basis)
    result = {"roots": [claims[k] for k in sorted(claims)], "warnings": warnings}
    if incomplete:
        result["incomplete"] = incomplete
    return result
