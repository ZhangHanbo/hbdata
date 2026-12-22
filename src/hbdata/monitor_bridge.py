"""One operation per authenticated SSH channel. Credentials stay on the observer host."""

from __future__ import annotations

import http.client
import json
import os
import re
import sys

from .catalog import MAX_BYTES, Problem
from .monitor_session import HOST, private_file, state_folder

API = "/api/v1/monitor"
MAX_RESPONSE = 32 * 1024 * 1024


def operation(message):
    if message == {"op": "snapshot"}:
        return "", None
    if message == {"op": "scan"}:
        return "/scan", b"{}"
    if isinstance(message, dict) and set(message) == {"op", "project_id", "limit_bytes"}:
        key, limit = message["project_id"], message["limit_bytes"]
        if (
            message["op"] == "budget"
            and isinstance(key, str)
            and re.fullmatch(r"prj_[a-f0-9]{24}", key)
            and (limit is None or type(limit) is int and 0 < limit <= MAX_BYTES)
        ):
            return "/budget", json.dumps({"project_id": key, "limit_bytes": limit}).encode()
    raise ValueError("Unsupported monitor operation")


def exchange(message):
    suffix, body = operation(message)
    with private_file(state_folder(create=False) / "session.json", os.O_RDONLY, "rb") as stream:
        session = json.loads(stream.read(4097))
    port, instance, token = session["port"], session["instance"], session["token"]
    if (
        type(port) is not int
        or not 1024 <= port <= 65535
        or not re.fullmatch(r"[a-f0-9]{36}", instance)
        or not re.fullmatch(r"[a-zA-Z0-9_-]{48}", token)
    ):
        raise ValueError
    conn = http.client.HTTPConnection(HOST, port, timeout=8)
    try:
        conn.request("GET", API + "/health")
        health = conn.getresponse()
        if (
            health.status != 200
            or health.will_close
            or json.loads(health.read(256)) != {"instance": instance}
        ):
            raise ValueError
        # Never reconnect between checking the instance and sending the bearer.
        conn.auto_open = 0
        headers = {"Authorization": "Bearer " + token}
        if body is not None:
            headers.update({"Content-Type": "application/json", "X-HBData-Request": "1"})
        conn.request("GET" if body is None else "POST", API + suffix, body, headers)
        reply = conn.getresponse()
        if reply.status == 404 and suffix == "/budget":
            return None
        if reply.status != 200:
            raise ValueError
        data = reply.read(MAX_RESPONSE + 1)
        if len(data) > MAX_RESPONSE or token.encode() in data or not data.startswith(b"{"):
            raise ValueError
        return data
    finally:
        conn.close()


def main():
    try:
        data = sys.stdin.buffer.read(4097)
        if len(data) > 4096:
            raise ValueError
        result = exchange(json.loads(data))
        if result is None:
            return 3
        sys.stdout.buffer.write(result)
        return 0
    except (OSError, ValueError, KeyError, TypeError, RuntimeError, Problem, http.client.HTTPException):
        return 1


if __name__ == "__main__":
    sys.exit(main())
