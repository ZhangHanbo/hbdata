"""One-shot host-side supervisor. No startup scan, scheduler or persistent worker."""

from __future__ import annotations

import fcntl
import json
import os
import re
import resource
import secrets
import select
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .catalog import Problem
from .history_safety import db_problem
from .monitor_session import private_file

MAX_REPLY = 32 * 1024**2
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"


def validate(request_id, base_id):
    if request_id is not None and (
        not isinstance(request_id, str) or not re.fullmatch(UUID, request_id)
    ):
        raise Problem("invalid", "请求编号无效", 422)
    if base_id is not None and (
        type(base_id) is not int or not 0 <= base_id <= 2**53 - 1 or not request_id
    ):
        raise Problem("invalid", "批次编号无效", 422)


def encode_reply(value):
    result = bytearray()
    for part in json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(",", ":")).iterencode(
        value
    ):
        part = part.encode()
        if len(result) + len(part) > MAX_REPLY:
            raise Problem("response_limit", "记录过大，请按项目查看", 413)
        result.extend(part)
    return result


@contextmanager
def writer(folder, request_id=""):
    with private_file(folder / "refresh.lock", os.O_RDWR | os.O_CREAT, "r+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Problem("busy", "该主机还有操作尚未退出，请稍后重试", 409) from None
        # Separate fixed slots bind cancellation to a single invocation, not a PID.
        os.pwrite(lock.fileno(), request_id.encode().ljust(128, b" "), 0)
        try:
            yield lock
        except Problem as exc:
            if exc.code != "busy":
                os.pwrite(lock.fileno(), b" " * 40, 0)
            raise
        else:
            os.pwrite(lock.fileno(), b" " * 40, 0)


def running(folder, cancel_id=None):
    if cancel_id is not None:
        validate(cancel_id, None)
    try:
        with private_file(
            folder / "refresh.lock",
            os.O_RDWR if cancel_id else os.O_RDONLY,
            "r+b" if cancel_id else "rb",
        ) as lock:
            # A status read while idle must not take a shared lock in front of
            # a starting writer. A non-empty slot alone is not proof of liveness.
            if not os.pread(lock.fileno(), 40, 0).strip() and cancel_id is None:
                return False
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                active = os.pread(lock.fileno(), 40, 0).strip()
                if cancel_id is not None and active == cancel_id.encode():
                    os.pwrite(lock.fileno(), active.ljust(40, b" "), 64)
                    return True
                if cancel_id is None:
                    return bool(active)
    except FileNotFoundError:
        pass
    if cancel_id is not None:
        raise Problem("stale", "没有对应的刷新任务，请读取最新记录", 409)
    return False


def _rss(pid):
    try:
        if sys.platform.startswith("linux"):
            with open(f"/proc/{pid}/statm", "rb") as f:
                return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        out = subprocess.run(
            ["/bin/ps", "-o", "rss=", "-p", str(pid)], capture_output=True, timeout=1, check=False
        )
        return int(out.stdout.strip() or b"0") * 1024
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def _terminate(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                # The child inherits the host lock until the kernel actually reaps it.
                raise Problem("busy", "任务正在退出，请勿重复刷新", 409) from None


def supervised(observer, *, snapshot=False, request_id=None, base_id=None, response_fd=None):
    validate(request_id, base_id)
    ticket = request_id or secrets.token_hex(16)
    timeout = max(1, min(540, int(os.getenv("HBDATA_SCAN_SECONDS", "540"))))
    budget = max(32, min(1024, int(os.getenv("HBDATA_SCAN_RSS_MIB", "512")))) * 1024**2
    disconnect = select.poll()
    if response_fd is not None:
        # An SSH adapter reads one finite stdin frame. Only loss of the output pipe
        # (not EOF on stdin) indicates that the remote caller has disappeared.
        disconnect.register(response_fd, select.POLLERR | select.POLLHUP)
    with writer(observer.folder, ticket) as lock:
        # The executable and module path are local constants, never request fields.
        args = [
            sys.executable,
            "-IB",
            "-c",
            "import sys; sys.path.insert(0,sys.argv[1]); from hbdata.monitor_runtime import worker; worker()",
            str(Path(__file__).resolve().parents[1]),
            str(lock.fileno()),
            str(os.getpid()),
        ]
        deadline = time.monotonic() + timeout
        job = json.dumps(
            [str(observer.home), str(observer.folder), snapshot, request_id, base_id, timeout, ticket]
        ).encode()
        child = subprocess.Popen(
            args,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            pass_fds=(lock.fileno(),),
        )
        try:
            while True:
                try:
                    out, _ = child.communicate(input=job, timeout=0.3)
                    break
                except subprocess.TimeoutExpired:
                    job = None
                    if response_fd is not None and disconnect.poll(0):
                        raise Problem("cancelled", "调用端已经断开，请重新读取记录", 409)
                    if time.monotonic() > deadline or _rss(child.pid) > budget:
                        raise Problem("timeout", "刷新达到时间或内存上限，请查看最后保存记录", 408)
                    if os.pread(lock.fileno(), 40, 64).strip() == ticket.encode():
                        raise Problem("cancelled", "已请求取消刷新，请核对最新快照", 409)
        finally:
            _terminate(child)
            for stream in (child.stdin, child.stdout):
                if stream:
                    stream.close()
        if child.returncode or not out:
            raise Problem("worker", "刷新进程异常退出，请检查最后保存记录", 503)
        data = json.loads(out)
        if "failure" in data:
            raise Problem(*data["failure"])
        return data


def worker():
    from .observer import Observer

    fd, parent = map(int, sys.argv[2:4])
    home, folder, snapshot, request, base, timeout, ticket = json.load(sys.stdin)
    os.umask(0o077)
    if sys.platform.startswith("linux"):
        cap = 1536 * 1024**2
        soft, hard = resource.getrlimit(resource.RLIMIT_AS)
        resource.setrlimit(resource.RLIMIT_AS, (min(v for v in (cap, soft, hard) if v > 0), hard))
    signal.alarm(timeout + 3)
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())

    def watch_parent():
        while not stop.wait(0.15):
            if os.getppid() != parent or os.pread(fd, 40, 64).strip() == ticket.encode():
                stop.set()
                # A disconnected supervisor cannot enforce the usual grace period.
                if os.getppid() != parent:
                    time.sleep(2)
                    os._exit(2)
                return

    threading.Thread(target=watch_parent, daemon=True).start()
    try:
        result = Observer(Path(home), Path(folder))._scan(snapshot, request, base, stop)
        try:
            response = encode_reply(result)
        except Problem:
            if result.get("snapshot", {}).get("saved"):
                raise Problem("read_after_write", "已保存，请重新读取", 503) from None
            raise
    except (Problem, sqlite3.Error, InterruptedError, OSError, MemoryError) as e:
        if isinstance(e, sqlite3.Error):
            e = db_problem(e)
        elif isinstance(e, InterruptedError):
            e = Problem("cancelled", "已取消刷新", 409)
        elif not isinstance(e, Problem):
            e = Problem("worker", "刷新资源不足或读取失败", 503)
        response = encode_reply({"failure": [e.code, e.message, e.status]})
    sys.stdout.buffer.write(response)
