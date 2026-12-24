"""Execute one local or SSH storage request and exit. No HTTP service is required."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
from pathlib import Path

from . import monitor_runtime as runtime
from .catalog import MAX_BYTES, Problem
from .monitor_session import state_folder
from .observer import Observer


def operation(message):
    if message == {"op": "snapshot"}:
        return "snapshot", ()
    if message == {"op": "scan"}:
        return "scan", ()
    if (
        isinstance(message, dict)
        and set(message) - {"base_id"} == {"op", "snapshot", "request_id"}
        and (
            message.get("base_id") is None
            or type(message["base_id"]) is int
            and 0 <= message["base_id"] <= MAX_BYTES
        )
        and message["op"] == "scan"
        and message["snapshot"] is True
        and isinstance(message["request_id"], str)
        and re.fullmatch(
            r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", message["request_id"]
        )
    ):
        return "scan", (message["request_id"], message.get("base_id"))
    if isinstance(message, dict):
        if (
            set(message) == {"op", "confirm"}
            and message["op"] == "recover"
            and message["confirm"] is True
        ):
            return "recover", (True,)
        if (
            set(message) == {"op", "request_id"}
            and message["op"] == "cancel"
            and isinstance(message["request_id"], str)
            and re.fullmatch(runtime.UUID, message["request_id"])
        ):
            return "cancel", (message["request_id"],)
        if (
            set(message) - {"latest_id"} == {"op", "project_id"}
            and message["op"] == "detail"
            and isinstance(message["project_id"], str)
            and re.fullmatch("prj_[a-f0-9]{24}", message["project_id"])
            and (
                "latest_id" not in message
                or type(message["latest_id"]) is int
                and 0 <= message["latest_id"] <= MAX_BYTES
            )
        ):
            return "detail", (message["project_id"], message.get("latest_id"))
    if isinstance(message, dict) and set(message) == {"op", "project_id", "limit_bytes"}:
        key, limit = message["project_id"], message["limit_bytes"]
        if (
            message["op"] == "budget"
            and isinstance(key, str)
            and re.fullmatch(r"prj_[a-f0-9]{24}", key)
            and (limit is None or type(limit) is int and 0 < limit <= MAX_BYTES)
        ):
            return "budget", (key, limit)
    raise ValueError("Unsupported storage operation")


def exchange(message, *, supervise=False):
    op, args = operation(message)
    observer = Observer(Path.home(), state_folder())
    if op == "scan":
        options = {
            "snapshot": bool(args),
            "request_id": args[0] if args else None,
            "base_id": args[1] if args else None,
        }
        return (
            runtime.supervised(observer, response_fd=sys.stdout.fileno(), **options)
            if supervise
            else observer.request_scan(**options)
        )
    if op == "cancel":
        return observer.cancel(*args)
    if op == "recover":
        return observer.recover(*args)
    if op == "detail":
        return observer.detail(*args)
    if op == "budget":
        return observer.budget(*args)
    return observer.snapshot()


def main():
    os.umask(0o077)
    try:
        data = sys.stdin.buffer.read(4097)
        if len(data) > 4096:
            raise ValueError
        message = json.loads(data)
        if isinstance(message, dict) and message.get("op") == "scan":
            os.nice(6)
        result = exchange(message, supervise=True)
        sys.stdout.buffer.write(runtime.encode_reply(result))
        return 0
    except Problem as exc:
        if exc.code in {"busy", "stale"}:
            return 4
        if exc.code == "unavailable":
            return 5
        codes = {
            "recovery_required": 6,
            "cancelled": 7,
            "timeout": 8,
            "response_limit": 9,
            "space": 10,
            "read_after_write": 11,
        }
        if exc.code in codes:
            return codes[exc.code]
        if exc.status == 404:
            return 3
        return 1
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error):
        return 1


if __name__ == "__main__":
    sys.exit(main())
