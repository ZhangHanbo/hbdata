"""Local passive monitor. No managed-store endpoints, installation or project writes."""

from __future__ import annotations

import argparse
import fcntl
import http.client
import json
import logging
import os
import re
import secrets
import socket
import subprocess
import sys
import time
import webbrowser
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from .catalog import Problem
from .monitor_session import HOST, private_file, state_folder
from .observer import Observer

PORT = 8766


def failure(status, code, message):
    return JSONResponse(
        {"error": {"code": code, "message": message, "details": {}}}, status_code=status
    )


class BudgetRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    project_id: str
    limit_bytes: int | None


def static_path():
    built = Path(__file__).resolve().parent / "static"
    if not built.exists():
        built = Path(__file__).resolve().parents[2] / "web" / "monitor-dist"
    if not (built / "index.html").is_file():
        raise Problem("missing_ui", "监控管理台尚未构建。")
    return built


def create_monitor_app(observer: Observer, token: str, instance: str, stop=None):
    @asynccontextmanager
    async def lifespan(app):
        observer.start()
        try:
            yield
        finally:
            observer.close()

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)

    @app.middleware("http")
    async def authorize(request: Request, call_next):
        host = request.headers.get("host", "")
        if not re.fullmatch(r"(127\.0\.0\.1|localhost)(:[1-9][0-9]{0,4})?", host):
            return failure(403, "forbidden", "仅允许本机访问")
        if request.headers.get("origin", "http://" + host) != "http://" + host:
            return failure(403, "forbidden", "拒绝跨站访问")
        if request.method not in {"HEAD", "GET", "POST"}:
            return failure(405, "forbidden", "该操作不可用")
        if (
            request.url.path.startswith("/api/")
            and request.url.path != "/api/v1/monitor/health"
            and not secrets.compare_digest(
                request.headers.get("authorization", "").encode(), ("Bearer " + token).encode()
            )
        ):
            return failure(401, "unauthorized", "请用本机监控启动器重新连接")
        if request.method == "POST":
            if (
                request.headers.get("x-hbdata-request") != "1"
                or request.headers.get("content-type", "").split(";")[0] != "application/json"
            ):
                return failure(403, "forbidden", "需要本机 JSON 请求标记")
            size = request.headers.get("content-length", "")
            if not size.isascii() or not size.isdigit() or len(size) > 5 or int(size) > 4096:
                return failure(413, "invalid", "请求体超出范围")
        response = await call_next(request)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Referrer-Policy": "no-referrer",
                "Cross-Origin-Resource-Policy": "same-origin",
                "Content-Security-Policy": "default-src 'self'; connect-src 'self'; object-src 'none'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'",
            }
        )
        return response

    @app.exception_handler(Problem)
    async def problem(request, exc):
        return failure(exc.status, exc.code, exc.message)

    @app.get("/api/v1/monitor/health")
    def health():
        return {"instance": instance}

    @app.get("/api/v1/monitor")
    async def snapshot():
        return JSONResponse(await run_in_threadpool(observer.snapshot))

    @app.post("/api/v1/monitor/scan")
    def scan():
        return observer.request_scan()

    @app.post("/api/v1/monitor/budget")
    def change(body: BudgetRequest):
        observer.history.budget(body.project_id, body.limit_bytes)
        return {"ok": True}

    @app.post("/api/v1/monitor/stop")
    def shutdown():
        if stop is not None:
            stop()
        return {"ok": True}

    static = static_path()

    @app.get("/")
    async def redirect():
        return RedirectResponse("/monitor")

    @app.get("/monitor")
    async def interface():
        return FileResponse(static / "index.html")

    app.mount("/", StaticFiles(directory=static))
    return app


def serve(folder: Path):
    os.umask(0o077)
    with (
        private_file(folder / "monitor.lock", os.O_RDWR | os.O_CREAT, "r+b") as lock,
        socket.socket() as listener,
    ):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # A concurrent invocation may be finishing a previous session.
            for _ in range(50):
                if session(folder):
                    return
                time.sleep(0.1)
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                break
            else:
                return
        try:
            listener.bind((HOST, PORT))
        except OSError:
            listener.bind((HOST, 0))
        listener.listen(64)
        static_path()
        os.nice(6)
        config = {
            "port": listener.getsockname()[1],
            "token": secrets.token_urlsafe(36),
            "instance": secrets.token_hex(18),
        }
        observer = Observer(Path.home(), folder)

        def shutdown():
            server.should_exit = True

        app = create_monitor_app(observer, config["token"], config["instance"], shutdown)
        server = uvicorn.Server(
            uvicorn.Config(app, proxy_headers=False, access_log=False, ws="none", log_level="warning")
        )
        with private_file(folder / "session.json", os.O_CREAT | os.O_RDWR, "r+") as state:
            state.write(json.dumps(config))
            state.truncate()
            state.flush()
            os.fsync(state.fileno())
        server.run(sockets=[listener])


def session(folder):
    try:
        with private_file(folder / "session.json", os.O_RDONLY, "r") as state:
            cfg = json.load(state)
        c = http.client.HTTPConnection(HOST, cfg["port"], timeout=1.0)
        try:
            c.request("GET", "/api/v1/monitor/health")
            reply = c.getresponse()
            if reply.status == 200 and json.loads(reply.read(256))["instance"] == cfg["instance"]:
                return cfg
        finally:
            c.close()
    except (OSError, ValueError, KeyError, TypeError, http.client.HTTPException):
        pass
    return None


def launch(action):
    folder = state_folder()
    if action == "serve":
        serve(folder)
        return
    cfg = session(folder)
    if not cfg and action in ("open", "start"):
        with private_file(folder / "monitor.log", os.O_WRONLY | os.O_CREAT | os.O_APPEND, "a") as log:
            subprocess.Popen(
                [sys.executable, "-IB", "-m", "hbdata.monitor", "serve"],
                cwd=folder,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=log,
                close_fds=True,
                start_new_session=True,
            )
        for _ in range(100):
            time.sleep(0.15)
            cfg = session(folder)
            if cfg:
                break
        if not cfg:
            raise Problem("unavailable", f"服务启动失败，请核对 {folder}/monitor.log")
    if not cfg:
        print("HBData 被动监控未运行。")
        return
    url = f"http://{HOST}:{cfg['port']}/monitor"
    if action == "open":
        if not webbrowser.open(url + "#token=" + cfg["token"]):
            raise Problem("browser", "浏览器未打开，请检查默认浏览器。")
    elif action == "stop":
        c = http.client.HTTPConnection(HOST, cfg["port"], timeout=5)
        try:
            c.request(
                "POST",
                "/api/v1/monitor/stop",
                body="{}",
                headers={
                    "Authorization": "Bearer " + cfg["token"],
                    "Content-Type": "application/json",
                    "X-HBData-Request": "1",
                },
            )
            if c.getresponse().status != 200:
                raise Problem("failed", "监控服务未确认停止请求。")
        finally:
            c.close()
        # Uvicorn closes the listener before finishing monitor shutdown.
        # Do not race the winding-down scanner for the next launch.
        with private_file(folder / "monitor.lock", os.O_RDWR, "r+b") as lock:
            for _ in range(300):
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(0.1)
                else:
                    print("被动监控已停止，历史记录保留。")
                    return
        raise Problem("shutdown", "后台服务正在完成停止操作，请稍后再启动。")
    print(f"HBData 被动监控 · {url}\n仅限本机，使用 hbdata-monitor open 连接。")


def main():
    parser = argparse.ArgumentParser(description="HBData 本机只读空间监控")
    parser.add_argument(
        "action", choices=["open", "start", "status", "stop", "serve"], default="open", nargs="?"
    )
    try:
        launch(parser.parse_args().action)
    except (OSError, Problem) as exc:
        logging.getLogger(__name__).error("%s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
