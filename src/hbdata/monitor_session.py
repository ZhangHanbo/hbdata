"""User-private observer state shared by the service and its SSH adapter."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

from .catalog import Problem

HOST = "127.0.0.1"


def state_folder(*, create=True):
    home = Path.home()
    base = home / "Library/Application Support" if sys.platform == "darwin" else home
    folder = base / ".hbdata-observer"
    if base.resolve(strict=True) != base or folder.is_symlink():
        raise Problem("unsafe", "监控状态目录不能包含链接")
    if create:
        folder.mkdir(mode=0o700, exist_ok=True)
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise Problem("unsafe", "监控状态目录必须是用户私有目录")
    return folder


def private_file(path, flags, mode):
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC | os.O_NONBLOCK, 0o600)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_nlink != 1
        or info.st_mode & 0o077
    ):
        os.close(fd)
        raise Problem("unsafe", "监控状态文件权限异常")
    return os.fdopen(fd, mode)
