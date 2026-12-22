"""Native macOS directory events, used as dirty hints only. Full scans remain authoritative."""

from __future__ import annotations

import ctypes as c
import ctypes.util
import os
import sys
import threading

# FSEvents.h: directory events with NoDefer, WatchRoot and IgnoreSelf.
_FLAGS = 0x2 | 0x4 | 0x8
_RESYNC = 0x1 | 0x2 | 0x4 | 0x8 | 0x20 | 0x40 | 0x80
_CALLBACK = c.CFUNCTYPE(
    None,
    c.c_void_p,
    c.c_void_p,
    c.c_size_t,
    c.POINTER(c.c_char_p),
    c.POINTER(c.c_uint32),
    c.POINTER(c.c_uint64),
)


def _bind(lib, name, result, *args):
    f = getattr(lib, name)
    f.argtypes = args
    f.restype = result
    return f


class DirectoryEvents:
    """Watch an explicit list of local developer roots without traversing them."""

    def __init__(self, paths, notify):
        self.paths = tuple(sorted(set(map(str, paths))))
        self.notify = notify
        self.active = False
        self.closed = threading.Event()
        self.ready = threading.Event()
        self.worker = threading.Thread(target=self._run, daemon=True, name="HBData-FSEvents")

    def start(self):
        if sys.platform == "darwin" and self.paths:
            self.worker.start()
            self.ready.wait(3)
        return self.active

    def close(self):
        self.closed.set()
        if self.worker.is_alive():
            self.worker.join(4)

    def _received(self, stream, context, count, paths, flags, ids):
        try:
            if count > 4096 or any(flags[i] & _RESYNC for i in range(count)):
                self.notify(None)
            else:
                self.notify({os.fsdecode(paths[i]).rstrip("/") for i in range(count) if paths[i]})
        except (OSError, UnicodeError, ValueError, RuntimeError):
            self.notify(None)

    def _run(self):
        try:
            self._listen()
        except (OSError, ValueError, AttributeError, RuntimeError):
            self.active = False
        finally:
            self.active = False
            self.ready.set()

    def _listen(self):
        cf = c.CDLL(ctypes.util.find_library("CoreFoundation"))
        fs = c.CDLL(ctypes.util.find_library("CoreServices"))
        ptr = c.c_void_p
        make_string = _bind(cf, "CFStringCreateWithCString", ptr, ptr, c.c_char_p, c.c_uint32)
        make_array = _bind(cf, "CFArrayCreate", ptr, ptr, c.POINTER(ptr), c.c_long, ptr)
        release = _bind(cf, "CFRelease", None, ptr)
        runloop = _bind(cf, "CFRunLoopGetCurrent", ptr)
        run = _bind(cf, "CFRunLoopRunInMode", c.c_int32, ptr, c.c_double, c.c_ubyte)
        default_mode = ptr.in_dll(cf, "kCFRunLoopDefaultMode")
        create = _bind(
            fs, "FSEventStreamCreate", ptr, ptr, _CALLBACK, ptr, ptr, c.c_uint64, c.c_double, c.c_uint32
        )
        schedule = _bind(fs, "FSEventStreamScheduleWithRunLoop", None, ptr, ptr, ptr)
        start = _bind(fs, "FSEventStreamStart", c.c_ubyte, ptr)
        stop = _bind(fs, "FSEventStreamStop", None, ptr)
        invalidate = _bind(fs, "FSEventStreamInvalidate", None, ptr)
        free = _bind(fs, "FSEventStreamRelease", None, ptr)
        callback = _CALLBACK(self._received)
        names = []
        array = stream = None
        try:
            for path in self.paths:
                name = make_string(None, os.fsencode(path), 0x08000100)
                if not name:
                    raise RuntimeError("invalid root")
                names.append(name)
            array = make_array(None, (ptr * len(names))(*names), len(names), None)
            if not array:
                return
            stream = create(None, callback, None, array, 2**64 - 1, 2.0, _FLAGS)
            if not stream:
                return
            schedule(stream, runloop(), default_mode)
            self.active = bool(start(stream))
            self.ready.set()
            while self.active and not self.closed.is_set():
                if run(default_mode, 0.5, False) in (1, 2):
                    break
        finally:
            if stream:
                if self.active:
                    stop(stream)
                invalidate(stream)
                free(stream)
            if array:
                release(array)
            for name in names:
                release(name)
