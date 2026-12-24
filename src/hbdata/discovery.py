"""Discover local project boundaries without executing repository tools.

The caller meters trees separately. Skipping a subtree *here* only prevents
discovering a second owner inside an existing project's dependencies.
"""

from __future__ import annotations

import hashlib
import os
import stat
import sys
from pathlib import Path

from .associations import DATA_CONTAINERS, tool_roots
from .scan_limits import Exhausted

_OPEN_DIR = os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY
_DATALESS = getattr(stat, "SF_DATALESS", 0x40000000 if sys.platform == "darwin" else 0)
_MAX_DEPTH = 24
_MAX_DIRS = 120_000
_MAX_ENTRIES = 2_000_000
# External assets/caches are inspected by the association layer. Never turn a
# Git LFS data repository into a separate code project just because of .git.
_EXTERNAL = {*DATA_CONTAINERS, "hbdaily 知识库", "anaconda3", "miniconda3", "miniforge3"}
_PERSONAL = {
    "applications",
    "library",
    "music",
    "movies",
    "pictures",
    "public",
    "mobile documents",
    "cloudstorage",
    "icloud drive",
    "google drive",
    "onedrive",
    "dropbox",
}
_CONTAINERS = {
    "projects",
    "repos",
    "repositories",
    "workspace",
    "workspaces",
    "code",
    "developer",
    "development",
    "src",
    "github",
    "git",
    "desktop",
    "documents",
    "downloads",
    "research",
    "papers",
}
_DEPENDENCIES = {
    "third_party",
    "thirdparty",
    "third-party",
    "vendor",
    "vendors",
    "node_modules",
    "site-packages",
    "bower_components",
    "pods",
    "venv",
    "env",
    "__pypackages__",
    "__pycache__",
    "__macosx",
    "coverage",
    "target",
    "build",
    "dist",
    "outputs",
    "artifacts",
    "checkpoints",
    "generated",
    "cache",
    "datasets",
}
_BUNDLES = (".app", ".framework", ".photoslibrary", ".bundle", ".pkg", ".dmg", ".xcodeproj")
_MANIFESTS = {
    "pyproject.toml",
    "setup.py",
    "package.json",
    "Cargo.toml",
    "go.mod",
    "CMakeLists.txt",
    "pom.xml",
    "build.gradle",
    "build.gradle.kts",
    "Package.swift",
    "composer.json",
    "Gemfile",
    "mix.exs",
    "Project.toml",
    "pubspec.yaml",
    "deno.json",
    "meson.build",
    "build.zig",
}
_SOURCES = {
    ".py",
    ".js",
    ".ts",
    ".jsx",
    ".tsx",
    ".swift",
    ".go",
    ".rs",
    ".cs",
    ".cpp",
    ".cc",
    ".c",
    ".m",
    ".rb",
    ".kt",
    ".java",
    ".r",
    ".jl",
    ".ipynb",
    ".tex",
    ".sh",
    ".scala",
    ".lua",
}
_EXCLUDED = [
    "范围为当前用户主目录下可访问的本地目录，不跨卷，不跟随符号链接或下载云端占位文件。",
    "跳过大部分隐藏目录、个人媒体、系统与云同步目录、Documents/Codex 生成区。数据集、模型和公共环境由目录关联单独核对。",
    "独立嵌套仓库和关联工作树单列。子模块、第三方依赖、虚拟环境和构建产物计入所属项目。",
]


def _identity(info: os.stat_result) -> str:
    # APFS file IDs plus birth time survive a same-volume rename. The macOS
    # device number can change at mount time, so do not use it as a primary key.
    birth = getattr(info, "st_birthtime", None)
    scope = f"birth:{birth!r}" if birth is not None else f"volume:{info.st_dev}"
    return "prj_" + hashlib.sha256(f"{scope}:{info.st_ino}".encode()).hexdigest()[:24]


def _git_pointer(fd: int, path: Path) -> tuple[str, Path | None]:
    """Parse only the Git metadata line, never follow a target or read config."""
    info = os.stat(".git", dir_fd=fd, follow_symlinks=False)
    if stat.S_ISDIR(info.st_mode):
        return "repo", None
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_size > 4096
        or info.st_nlink != 1
        or getattr(info, "st_flags", 0) & _DATALESS
    ):
        return "", None
    ref = os.open(".git", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    try:
        opened = os.fstat(ref)
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(info, opened):
            return "", None
        raw = os.read(ref, 4097)
    finally:
        os.close(ref)
    if not raw.startswith(b"gitdir: ") or len(raw) > 4096 or b"\x00" in raw:
        return "", None
    target = Path(os.path.normpath(path / os.fsdecode(raw[8:].strip())))
    if target.parent.name == "worktrees" and target.parent.parent.name == ".git":
        return "worktree", target.parents[2]
    if any(p.name == "modules" and p.parent.name == ".git" for p in target.parents):
        return "submodule", None
    return "repo", None


class _Scan:
    def __init__(self, home: Path, guard=None):
        self.guard = guard
        self.home = home
        self.items: dict[Path, dict] = {}
        self.links: dict[Path, Path] = {}
        self.scopes: list[str] = []
        self.warnings: list[str] = []
        self.device = None
        self.visited: set[tuple[int, int]] = set()
        self.entries = 0
        self.limit_hit = False
        self.tools: set[Path] = set()

    def warn(self, path: Path, what: str):
        if len(self.warnings) < 30:
            self.warnings.append(f"{what} · {str(path).encode('utf-8', 'replace').decode()}")
        elif len(self.warnings) == 30:
            self.warnings.append("还有其他范围未核实，当前发现结果不完整。")

    def _skip(self, path: Path, inside: bool) -> bool:
        if path in self.tools:
            return True
        name = path.name.casefold()
        if (name.startswith(".") and name != ".github") or name.endswith(_BUNDLES):
            return True
        if path.parent == self.home and name in _PERSONAL | _EXTERNAL:
            return True
        if path.parent == self.home and name.startswith(("onedrive - ", "dropbox (", "google drive ")):
            return True
        if (
            path.parent.parent == self.home
            and path.parent.name.casefold() == "documents"
            and name == "codex"
        ):
            return True
        if path.parent.parent == self.home and path.parent.name.casefold() == "projects":
            return False
        if name.endswith(("_files", ".files")) and path.parent.name.casefold() == "downloads":
            return True
        return (inside and name in _DEPENDENCIES) or name in {
            "node_modules",
            "site-packages",
            "__pycache__",
            "__macosx",
        }

    def _collect(self, fd: int):
        children = []
        markers = set()
        source_count = 0
        with os.scandir(fd) as candidates:
            for entry in candidates:
                if self.guard:
                    self.guard.step()
                self.entries += 1
                if self.entries > _MAX_ENTRIES:
                    self.limit_hit = True
                    break
                name = entry.name
                if entry.is_symlink():
                    continue
                if name in {".git", ".hg", ".svn"}:
                    markers.add(name)
                    continue
                if name.startswith(".") and name != ".github":
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if name.endswith(".xcodeproj"):
                        markers.add("Xcode")
                    if len(children) >= _MAX_DIRS:
                        self.limit_hit = True
                        break
                    children.append(name)
                elif entry.is_file(follow_symlinks=False):
                    if name in _MANIFESTS or name in {"README.md", "pyvenv.cfg", "requirements.txt"}:
                        markers.add(name)
                    if name.endswith((".csproj", ".sln")):
                        markers.add(".NET")
                    if source_count < 2 and os.path.splitext(name)[1].casefold() in _SOURCES:
                        source_count += 1
        return children, markers, source_count

    def _basis(self, fd, path, inside, markers, sources):
        primary = path.parent.parent == self.home and path.parent.name.casefold() == "projects"
        if ".git" in markers:
            kind, related = _git_pointer(fd, path)
            if kind == "submodule" and inside:
                return "skip", ""
            if kind == "worktree":
                self.links[path] = related
                return kind, "Git 关联工作树"
            if kind:
                return "repo", "Git 仓库"
        if markers & {".hg", ".svn"}:
            return "repo", "版本控制目录"
        if primary:
            return "project", "projects 直属目录"
        if inside or (path.parent == self.home and path.name.casefold() in _CONTAINERS):
            return "", ""
        manifests = markers & (_MANIFESTS | {"Xcode", ".NET"})
        if manifests:
            return "project", f"工程声明 {min(manifests)}"
        if sources and (
            sources >= 2
            or markers & {"README.md", "requirements.txt"}
            or path.parent.name.casefold() in _CONTAINERS
        ):
            return "project", "源码或论文源文件"
        return "", ""

    def _register(self, path, info, kind, basis):
        if self.guard and len(self.items) >= self.guard.limits.roots:
            raise Exhausted("工程数量超过本轮上限")
        self.items[path] = {
            "id": _identity(info),
            "name": path.name,
            "path": str(path),
            "parent_id": None,
            "basis": basis,
            "kind": kind,
        }

    def visit(self, fd: int, path: Path, depth: int, inside: bool = False):
        info = os.fstat(fd)
        key = (info.st_dev, info.st_ino)
        if depth == 0:
            self.device = info.st_dev
        if info.st_dev != self.device or key in self.visited:
            return
        self.visited.add(key)
        if depth == 1:
            self.scopes.append(str(path))
        children, markers, sources = self._collect(fd)
        if (
            self.limit_hit
            or "pyvenv.cfg" in markers
            or (path.name == ".github" and ".git" not in markers)
        ):
            return
        selected = False
        if depth:
            kind, basis = self._basis(fd, path, inside, markers, sources)
            if kind == "skip":
                return
            if kind:
                self._register(path, info, kind, basis)
                selected = True
        count = len(self.items)
        # Prioritize primary workspaces if another part of the home contains
        # more entries than a single-pass safety bound permits.
        ordered = sorted(children)
        if depth == 0:
            ordered.sort(key=lambda child: child.casefold() not in {"projects", "research", "papers"})
        for name in ordered:
            if self.guard:
                self.guard.check()
            if self.limit_hit:
                return
            child = path / name
            if self._skip(child, inside or selected):
                continue
            if len(self.visited) >= _MAX_DIRS:
                self.limit_hit = True
                return
            if depth >= _MAX_DEPTH:
                self.warn(child, "超过发现深度")
                continue
            try:
                name.encode("utf-8")
                sub = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if getattr(sub, "st_flags", 0) & _DATALESS:
                    self.warn(child, "云端占位目录未读取")
                    continue
                if sub.st_dev != self.device:
                    continue
                subfd = os.open(name, _OPEN_DIR, dir_fd=fd)
                try:
                    if not os.path.samestat(sub, os.fstat(subfd)):
                        self.warn(child, "目录已变化，等待复核")
                        continue
                    self.visit(subfd, child, depth + 1, inside or selected)
                finally:
                    os.close(subfd)
            except InterruptedError:
                raise
            except UnicodeError:
                self.warn(child, "目录名无法表示")
            except OSError:
                self.warn(child, "目录不可达或扫描时发生变化")
        if (
            depth == 1
            and not selected
            and "README.md" in markers
            and len(self.items) - count >= 2
            and path.name.casefold() not in _CONTAINERS
        ):
            self._register(path, info, "project", "含说明文档与多个独立仓库的工程集合")

    def result(self):
        if self.limit_hit:
            self.warnings.append("达到单轮目录发现上限，当前结果不完整。")
        for path, item in self.items.items():
            for parent in path.parents:
                if parent in self.items:
                    item["parent_id"] = self.items[parent]["id"]
                    break
            linked = self.links.get(path)
            if linked in self.items:
                item["related_id"] = self.items[linked]["id"]
            elif linked is not None:
                self.warn(path, "工作树主仓库未定位")
        return {
            "projects": [self.items[p] for p in sorted(self.items)],
            "warnings": self.warnings,
            "scopes": sorted(self.scopes),
            "excluded": list(_EXCLUDED),
        }


def discover(home: Path, *, guard=None) -> dict:
    """Return independent local roots, their nearest owners, and scan boundaries."""
    path = Path(home).absolute()
    scan = _Scan(path, guard)
    try:
        fd = os.open(path, _OPEN_DIR)
        try:
            scan.tools = {path / name for name in tool_roots(path, guard=guard)}
            scan.visit(fd, path, 0)
        finally:
            os.close(fd)
    except InterruptedError:
        raise
    except OSError:
        scan.warn(path, "主目录不可访问")
    if scan.limit_hit and guard:
        raise Exhausted("目录发现超限，无法确认计量边界")
    return scan.result()
