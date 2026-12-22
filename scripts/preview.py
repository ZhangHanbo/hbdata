"""Launch an isolated, persisted HBData demo. No scheduler or existing project is used."""

import secrets
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

import uvicorn

from hbdata import storage
from hbdata.catalog import Problem
from hbdata.engine import Engine
from hbdata.server import create_app


def seed(engine: Engine):
    def call(operation, **arguments):
        return engine.execute(engine.admin_token, operation, arguments)

    for index, (key, title, amount) in enumerate(
        (
            ("sim-example", "示例 · 仿真评测", 160),
            ("training-example", "示例 · 训练回放", 864),
            ("archive-example", "示例 · 实验归档", 336),
        )
    ):
        project = call("projects.register", project_id=key, name=title, limit_bytes=1024**2)
        inbox = Path(project["inbox"]) / "sample"
        inbox.mkdir(mode=0o700)
        with (inbox / "signal.bin").open("xb") as data:
            data.write(bytes([index + 1]) * amount * 1024)
        obj = call(
            "assets.import_tree",
            project_id=key,
            source="sample",
            request_id="demo-import",
            name="合成信号样本",
            kind="dataset",
        )
        call("retention.pin", project_id=key, version_id=obj["version_id"])
        if index == 0:
            call(
                "assets.import_tree",
                project_id=key,
                source="sample",
                request_id="demo-public",
                name="示例公共数据",
                kind="dataset",
                public=True,
            )
        run = call(
            "runs.begin",
            project_id=key,
            request_id="example-run",
            reserve_bytes=8192,
            inputs=[obj["version_id"]],
        )
        rid = run["run_id"]
        if index == 1:
            # Only a local mock receipt. No network transfer or remote execution.
            h = call(
                "handoffs.prepare",
                project_id=key,
                run_id=rid,
                backend="ssh",
                target="mock-host",
                attempt_id="demo",
            )
            returned = Path(project["inbox"]) / "return"
            returned.mkdir(mode=0o700)
            with (returned / "report.txt").open("x") as data:
                data.write("本地生成的回传样本")
            for status, digest in [("submitted", ""), ("completed", storage.scan(returned)["digest"])]:
                call(
                    "handoffs.record",
                    project_id=key,
                    handoff_id=h["handoff_id"],
                    status=status,
                    receipt=digest,
                )
            call(
                "handoffs.receive",
                project_id=key,
                handoff_id=h["handoff_id"],
                name="模拟回传",
                source="return",
                request_id="demo-receive",
            )
        with (Path(run["output"]) / "size.txt").open("x") as data:
            data.write(str(obj["bytes"]))
        stage = call("outputs.stage", project_id=key, run_id=rid, name="样本统计")
        call("outputs.commit", project_id=key, stage_id=stage["stage_id"], request_id="demo-publish")
        call("runs.finish", project_id=key, run_id=rid)


def main():
    lab = Path(__file__).resolve().parents[1] / ".lab"
    if lab.is_symlink():
        raise SystemExit("示例目录不能为符号链接")
    lab.mkdir(mode=0o700, exist_ok=True)
    root = lab / "preview"
    fresh = not root.exists()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        engine = Engine(root)
        try:
            if fresh:
                seed(engine)
            # Use a transient credential for this demo session, never the stored root token.
            engine.admin_token = secrets.token_urlsafe(32)
            url = f"http://127.0.0.1:{port}/"
            server = uvicorn.Server(
                uvicorn.Config(create_app(engine), access_log=False, proxy_headers=False, ws="none")
            )

            def launch():
                for _ in range(300):
                    if server.started:
                        webbrowser.open(url + "#token=" + engine.admin_token)
                        return
                    time.sleep(0.05)

            print(f"HBData 合成示例 · {url}\n只使用 {root}\n按 Ctrl+C 停止服务。", flush=True)
            threading.Thread(target=launch, daemon=True).start()
            server.run(sockets=[listener])
        finally:
            engine.close()


if __name__ == "__main__":
    try:
        main()
    except (OSError, Problem) as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from exc
