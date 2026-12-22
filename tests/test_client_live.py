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


def test_client_live():
    lab = Path(__file__).resolve().parents[1] / ".lab"
    lab.mkdir(exist_ok=True)
    engine = Engine(lab / f"client-{uuid4().hex}")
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

            # Keep the real host's production limits unchanged. A small CI disk
            # may need an explicit floor in this brand new synthetic catalog.
            if admin.overview()["disk"]["available_bytes"] < 1024**2:
                preview = admin.policies.preview({"floor_bytes": 1024**2})
                admin.policies.confirm(preview["preview_id"])
            folder = Path(project["inbox"]) / "sample"
            folder.mkdir()
            (folder / "data.txt").write_bytes(b"42")
            asset = client.assets.import_tree("probe", "sample", folder, "import-1")
            replay = client.assets.import_tree("probe", "sample", folder, "import-1")
            assert replay["version_id"] == asset["version_id"]
            assert client.assets.verify("probe", asset["version_id"])["verified"]
            assert client.budget.status("probe")["used_bytes"] == 2
        finally:
            server.should_exit = True
            worker.join(timeout=10)
            assert not worker.is_alive()
