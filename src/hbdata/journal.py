"""Read the macOS event history only during an explicit refresh.

Checkpoints refer to the beginning of the scan. Anything that changes during
that scan is therefore eligible again, even if this process dies mid-request.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path


def collect(home: Path, previous: dict, marker=None):
    """Return (next checkpoint, changed paths or None, fallback reason)."""
    if sys.platform != "darwin":
        return {}, None, "系统没有可回放的变更历史，已核查全部元数据"
    try:
        return _darwin(home, previous, marker)
    except (OSError, ValueError, AttributeError, RuntimeError, TypeError, OverflowError):
        return {}, None, "无法读取变更历史，已扩大核查范围"


def _darwin(home, previous, marker):
    import ctypes as c

    from .events import _CALLBACK, _bind

    cf = c.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
    fs = c.CDLL("/System/Library/Frameworks/CoreServices.framework/CoreServices")
    ptr = c.c_void_p
    release = _bind(cf, "CFRelease", None, ptr)
    info = home.stat()
    uid = _bind(fs, "FSEventsCopyUUIDForDevice", ptr, c.c_int32)(info.st_dev)
    if not uid:
        raise RuntimeError("history unavailable")
    try:
        text = _bind(cf, "CFUUIDCreateString", ptr, ptr, ptr)(None, uid)
        if not text:
            raise RuntimeError("volume identity unavailable")
        try:
            buf = c.create_string_buffer(64)
            if not _bind(cf, "CFStringGetCString", c.c_ubyte, ptr, c.c_char_p, c.c_long, c.c_uint32)(
                text, buf, 64, 0x08000100
            ):
                raise RuntimeError("unknown volume")
            device = buf.value.decode("ascii")
        finally:
            release(text)
    finally:
        release(uid)
    end = _bind(fs, "FSEventsGetCurrentEventId", c.c_uint64)()
    current = {"device": device, "inode": info.st_ino, "cursor": end}
    start = previous.get("cursor")
    if (
        type(start) is not int
        or not 0 < start <= end
        or previous.get("device") != device
        or previous.get("inode") != info.st_ino
    ):
        return current, None, "首次核查或卷标识已变化"

    paths = set()
    bad = done = barrier = False
    base = str(home)

    @_CALLBACK
    def receive(_stream, _ctx, count, names, flags, _ids):
        nonlocal done, bad, barrier
        try:
            for i in range(count):
                flag = flags[i]
                if flag & 0x10:
                    done = True
                if flag & (0x02 | 0x04 | 0x08 | 0x20 | 0x40 | 0x80) or len(paths) >= 16384:
                    bad = True
                    break
                if flag & 0x10:
                    continue
                if not names[i]:
                    bad = True
                    break
                name = os.fsdecode(names[i]).rstrip("/")
                if name.startswith("/System/Volumes/Data/"):
                    name = name[len("/System/Volumes/Data") :]
                if name != base and not name.startswith(base + "/"):
                    bad = True
                    break
                if name == str(marker) and _ids[i] > end:
                    barrier = True
                else:
                    paths.add(name)
        except (UnicodeError, OSError, ValueError, RuntimeError, TypeError):
            bad = True

    runloop = _bind(cf, "CFRunLoopGetCurrent", ptr)
    run = _bind(cf, "CFRunLoopRunInMode", c.c_int32, ptr, c.c_double, c.c_ubyte)
    mode = ptr.in_dll(cf, "kCFRunLoopDefaultMode")
    make = _bind(
        fs, "FSEventStreamCreate", ptr, ptr, _CALLBACK, ptr, ptr, c.c_uint64, c.c_double, c.c_uint32
    )
    schedule = _bind(fs, "FSEventStreamScheduleWithRunLoop", None, ptr, ptr, ptr)
    launch = _bind(fs, "FSEventStreamStart", c.c_ubyte, ptr)
    flush = _bind(fs, "FSEventStreamFlushSync", None, ptr)
    stop = _bind(fs, "FSEventStreamStop", None, ptr)
    invalidate = _bind(fs, "FSEventStreamInvalidate", None, ptr)
    free = _bind(fs, "FSEventStreamRelease", None, ptr)
    name = _bind(cf, "CFStringCreateWithCString", ptr, ptr, c.c_char_p, c.c_uint32)(
        None, os.fsencode(base), 0x08000100
    )
    array = stream = None
    started = False
    try:
        if not name:
            raise RuntimeError("invalid path")
        array = _bind(cf, "CFArrayCreate", ptr, ptr, c.POINTER(ptr), c.c_long, ptr)(
            None, (ptr * 1)(name), 1, None
        )
        if not array:
            raise RuntimeError("invalid path array")
        # Historical events and a short, live window, including self events.
        stream = make(None, receive, None, array, start, 0.001, 0x02 | 0x04 | 0x10)
        if not stream:
            raise RuntimeError("no stream")
        schedule(stream, runloop(), mode)
        started = bool(launch(stream))
        if not started:
            raise RuntimeError("no event history")
        # A freshly modified file can precede the daemon's history by a batch.
        # Require delivery of a *later*, private lock event before trusting an empty replay.
        if marker is None or not marker.is_relative_to(home):
            raise RuntimeError("no event fence")
        os.utime(marker, follow_symlinks=False)
        deadline = time.monotonic() + 0.035
        while not (done and barrier) and not bad and time.monotonic() < deadline:
            if run(mode, 0.01, True) in (1, 2):
                break
        if done and barrier and not bad:
            flush(stream)
    finally:
        if stream:
            if started:
                stop(stream)
            invalidate(stream)
            free(stream)
        if array:
            release(array)
        if name:
            release(name)
    if bad or not (done and barrier):
        return current, None, "事件历史不完整，已扩大核查范围"
    return current, paths, None
