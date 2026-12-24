"""Check SDK calls against a real ASGI service on a loopback-only random port."""

import socket
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest
import uvicorn

from hbdata import Client, HBDataError
from hbdata.engine import ENDPOINTS, Engine
from hbdata.server import create_app


def test_client_live(managed_volume):
    lab = Path(__file__).resolve().parents[1] / ".lab"
    lab.mkdir(exist_ok=True)
    root = lab / f"client-{uuid4().hex}"
    managed_volume(root)
    engine = Engine(root)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(
            uvicorn.Config(create_app(engine), access_log=False, log_config=None, ws="none")
        )
        worker = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and worker.is_alive() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            admin = Client(url, engine.admin_token, timeout=5)
            for operation in ENDPOINTS:
                group, method = operation.split(".")
                assert callable(getattr(getattr(admin, group), method))
            assert admin.overview()["role"] == "admin"
            project = admin.projects.register("probe")
            client = Client(url, project["token"], timeout=5)
            assert client.overview()["role"] == "project"
            with pytest.raises(HBDataError) as denied:
                client.projects.token("probe")
            assert denied.value.status == 403
            assert denied.value.code == "forbidden"

            folder = Path(project["inbox"]) / "sample"
            folder.mkdir()
            (folder / "data.txt").write_bytes(b"42")
            asset = client.assets.import_tree("probe", "sample", folder, "import-1")
            replay = client.assets.import_tree("probe", "sample", folder, "import-1")
            assert replay["version_id"] == asset["version_id"]
            assert client.assets.verify("probe", asset["version_id"])["verified"]
            assert client.budget.status("probe")["used_bytes"] == 2
            run = client.runs.begin("probe", "job-1", 128)
            rid = run["run_id"]
            stage = client.outputs.stage("probe", rid, "scores", request_id="stage-1")
            assert client.outputs.stage("probe", rid, "scores", request_id="stage-1") == stage
            assert client.outputs.pending("probe", rid)["items"][0]["stage_id"] == stage["stage_id"]
            client.outputs.abort("probe", stage["stage_id"])
            client.runs.finish("probe", rid, "cancelled")
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive()
