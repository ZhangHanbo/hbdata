"""Loopback-only FastAPI transport and bundled offline Web UI."""

from __future__ import annotations

import json
import re
import socket
import sqlite3
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from .catalog import Problem
from .engine import Engine


def failure(exc):
    return JSONResponse(
        {"error": {"code": exc.code, "message": exc.message, "details": exc.details}},
        status_code=exc.status,
    )


def create_app(engine: Engine):
    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            engine.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def local(request: Request, call_next):
        host = request.headers.get("host", "")
        if not re.fullmatch(r"(127\.0\.0\.1|localhost)(:[1-9][0-9]{0,4})?", host):
            return failure(Problem("forbidden", "仅支持本机访问", 403))
        origin = request.headers.get("origin")
        if origin is not None and origin != "http://" + host:
            return failure(Problem("forbidden", "拒绝跨站访问", 403))
        if request.method not in ("GET", "HEAD", "POST"):
            return failure(Problem("forbidden", "不支持的请求方法", 405))
        result = await call_next(request)
        result.headers.update(
            {
                "Cache-Control": "no-store",
                "Referrer-Policy": "no-referrer",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; connect-src 'self'",
                "Cross-Origin-Resource-Policy": "same-origin",
            }
        )
        return result

    async def rpc(request, op):
        try:
            auth = request.headers.get("authorization", "")
            if not auth.startswith("Bearer ") or len(auth) > 256:
                raise Problem("unauthorized", "请提供本机令牌", 401)
            payload = {}
            if request.method == "POST":
                if (
                    request.headers.get("x-hbdata-request") != "1"
                    or request.headers.get("content-type", "").split(";")[0] != "application/json"
                ):
                    raise Problem("forbidden", "需要本机 JSON 请求标记", 403)
                body = bytearray()
                async for data in request.stream():
                    if len(body) + len(data) > 65536:
                        raise Problem("too_large", "请求体超过 64 KiB", 413)
                    body.extend(data)
                try:
                    payload = json.loads(body)
                    if not isinstance(payload, dict):
                        raise Problem("invalid", "请求体应为 JSON 对象", 422)
                    json.dumps(payload, ensure_ascii=False, allow_nan=False).encode()
                except (ValueError, RecursionError) as exc:
                    raise Problem("invalid", "无效的 JSON 对象", 422) from exc
            return await run_in_threadpool(engine.execute, auth[7:], op, payload)
        except Problem as exc:
            return failure(exc)

    @app.get("/api/v1/overview")
    async def overview(request: Request):
        return await rpc(request, "overview")

    @app.post("/api/v1/{operation}")
    async def operation(request: Request, operation: str):
        return await rpc(request, operation)

    static = Path(__file__).parent / "static"
    if not static.is_dir():
        static = Path(__file__).resolve().parents[2] / "web" / "dist"
    if (static / "index.html").is_file():
        app.mount("/", StaticFiles(directory=static, html=True))
    return app


def serve(root: Path, port: int = 8765):
    # Validate and bind the selected local port before exposing any startup URL.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        try:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("127.0.0.1", port))
            listener.listen(128)
            engine = Engine(root)
        except (OSError, Problem, sqlite3.Error) as exc:
            raise SystemExit(str(exc)) from exc
        try:
            url = f"http://127.0.0.1:{listener.getsockname()[1]}/"
            print(f"HBData  {url}\n管理员令牌文件  {engine.root / 'admin.token'}", flush=True)
            if sys.stdout.isatty():
                print(f"仅在本机打开，勿转发  {url}#token={engine.admin_token}", flush=True)
            server = uvicorn.Server(
                uvicorn.Config(create_app(engine), proxy_headers=False, access_log=False, ws="none")
            )
            server.run(sockets=[listener])
        finally:
            engine.close()
