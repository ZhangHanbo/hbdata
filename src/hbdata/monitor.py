"""Optional foreground viewer for manual refreshes. No scan runs at startup."""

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
import time
import webbrowser
from pathlib import Path
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from . import monitor_runtime as runtime
from .catalog import Problem
from .monitor_session import HOST, private_file, state_folder
from .observer import Observer

PORT = 8766


def failure(status, code, message):
    return JSONResponse(
        {"error": {"code": code, "message": message, "details": {}}}, status_code=status
    )


class Confirmation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    confirm: bool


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
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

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
    def scan(snapshot: bool = False, request_id: str | None = None, base_id: int | None = None):
        return runtime.supervised(observer, snapshot=snapshot, request_id=request_id, base_id=base_id)

    @app.get("/api/v1/monitor/detail")
    def detail(project_id: str, latest_id: int | None = None):
        return observer.detail(project_id, latest_id)

    @app.post("/api/v1/monitor/cancel")
    def cancel(request_id: str):
        return observer.cancel(request_id)

    @app.post("/api/v1/monitor/recover")
    def recover(body: Confirmation):
        return observer.recover(body.confirm)

    @app.post("/api/v1/monitor/budget")
    def change(body: BudgetRequest):
        return observer.budget(body.project_id, body.limit_bytes)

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


def serve(folder: Path, *, open_browser=False):
    os.umask(0o077)
    with (
        private_file(folder / "monitor.lock", os.O_RDWR | os.O_CREAT, "r+b") as lock,
        socket.socket() as listener,
    ):
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Problem("busy", "独立查看器正在启动，请稍后再试。") from None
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
        if open_browser:
            open_viewer(config)
        server.run(sockets=[listener])


def open_viewer(cfg):
    url = f"http://{HOST}:{cfg['port']}/monitor"
    if not webbrowser.open(url + "#token=" + cfg["token"]):
        raise Problem("browser", "浏览器未打开，请检查默认浏览器。")


def session(folder):
    # A stale session file is not evidence of a live viewer.
    try:
        with private_file(folder / "monitor.lock", os.O_RDONLY, "rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
                return None
            except BlockingIOError:
                pass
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


def launch(action, request_id=None):
    folder = state_folder()
    if action == "refresh":
        os.nice(6)
        request_id = request_id or str(uuid4())
        runtime.validate(request_id, None)
        print("本轮刷新编号 " + request_id, flush=True)
        result = runtime.supervised(
            Observer(Path.home(), folder), snapshot=True, request_id=request_id
        )["snapshot"]
        print("本次空间统计已完成。" if result["saved"] else "历史库或磁盘空间不足，本次未保存。")
        if not result["saved"]:
            print(json.dumps(result, ensure_ascii=False))
        return
    if action == "status" and runtime.running(folder):
        print("该主机有一轮手动刷新正在执行。")
    cfg = session(folder)
    if action == "open":
        if cfg:
            open_viewer(cfg)
        else:
            print("独立查看器在前台运行。仅在点击刷新后扫描。按 Ctrl+C 退出。", flush=True)
            serve(folder, open_browser=True)
        return
    if not cfg:
        print("当前为手动刷新模式，独立查看器未运行。")
        return
    if action == "stop":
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
        # Wait until the foreground viewer has actually released its listener.
        with private_file(folder / "monitor.lock", os.O_RDWR, "r+b") as lock:
            for _ in range(300):
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    time.sleep(0.1)
                else:
                    print("独立查看器已停止，历史记录保留。")
                    return
        raise Problem("shutdown", "独立查看器正在退出。")
    print("独立查看器正在运行，仅手动刷新。")


def main():
    parser = argparse.ArgumentParser(description="HBData 手动空间统计")
    parser.add_argument(
        "action",
        choices=["open", "refresh", "status", "stop", "recover", "cancel"],
        default="open",
        nargs="?",
    )
    parser.add_argument("--confirm", action="store_true", help="确认验证独立恢复副本并启用")
    parser.add_argument("--request-id", help="指定刷新或取消的请求 UUID")
    try:
        args = parser.parse_args()
        if args.action == "recover":
            Observer(Path.home(), state_folder()).recover(args.confirm)
            print("已验证并启用恢复副本，保留原账本和日志。")
        elif args.action == "cancel":
            Observer(Path.home(), state_folder()).cancel(args.request_id)
            print("已请求取消。")
        else:
            launch(args.action, args.request_id)
    except (OSError, Problem) as exc:
        logging.getLogger(__name__).error("%s", exc)
        raise SystemExit(1) from exc


if __name__ == "__main__":
    main()
