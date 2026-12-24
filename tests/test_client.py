"""Exercise the public SDK and CLI against an ephemeral loopback HTTP stub."""

from __future__ import annotations

import contextlib
import io
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import patch

from hbdata import Client, HBDataError
from hbdata.cli import main

_TOKEN = "synthetic-project-token"


class _Echo(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        self.server.requests.append(self.path)
        if self.path == "/api/v1/test.redirect":
            self.send_response(307)
            self.send_header("Location", "/should-not-forward")
            self.end_headers()
            return
        encoded = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        payload = {
            "path": self.path,
            "verb": self.command,
            "token_valid": self.headers.get("Authorization") == f"Bearer {_TOKEN}",
            "marker": self.headers.get("X-HBData-Request"),
            "type": self.headers.get("Content-Type"),
            "params": json.loads(encoded) if encoded else {},
        }
        status = 200
        if self.path == "/api/v1/test.forbidden":
            status = 403
            payload = {"error": {"code": "DENIED", "message": "拒绝", "details": {"role": "owner"}}}
        data = b"not JSON" if self.path == "/api/v1/test.invalid" else json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_POST = do_GET


class TestClient(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Echo)
        cls.server.requests = []
        cls.thread = threading.Thread(target=cls.server.serve_forever, args=(0.025,), daemon=True)
        cls.thread.start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}"
        cls.client = Client(cls.url, _TOKEN)

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.thread.join()
        cls.server.server_close()

    def cli(self, *argv, stdin="", token=_TOKEN, expected=0):
        out, err = io.StringIO(), io.StringIO()
        env = {"HBDATA_URL": self.url, "HBDATA_TOKEN": token}
        with (
            patch.dict(os.environ, env),
            patch("sys.stdin", io.StringIO(stdin)),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = main(list(argv))
        self.assertEqual(code, expected, err.getvalue())
        self.assertFalse((out if expected else err).getvalue())
        text = (err if expected else out).getvalue()
        self.assertNotIn(_TOKEN, text)
        if "--json" in argv:
            self.assertEqual(len(text.splitlines()), 1)
        return json.loads(text)

    def test_overview_and_no_proxy(self):
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""}):
            response = self.client.overview()
            self.assertEqual(response, self.cli("--url", self.url, "--json", "overview"))
            self.assertEqual(response["path"], "/api/v1/overview")
            self.assertEqual(response["verb"], "GET")
            self.assertTrue(response["token_valid"])

    def test_operations(self):
        # Every operation has a Python method and an equivalent command.
        p = {"project_id": "test"}
        run = {**p, "run_id": "run"}
        asset = {**p, "version_id": "version"}
        incoming = {"source": "data", "request_id": "request", "name": "输入"}
        args = {
            "projects.register": {**p, "name": "合成", "limit_bytes": 1024},
            "projects.token": p,
            "policies.effective": p,
            "policies.preview": {**p, "changes": {"temp_days": 7}},
            "policies.confirm": {"preview_id": "preview"},
            "policies.pause": {"paused": False},
            "assets.import_tree": {**p, **incoming, "kind": "dataset", "public": True},
            "assets.resolve": asset,
            "assets.verify": asset,
            "assets.materialize": {**asset, "request_id": "request", "writable": True},
            "runs.begin": {
                **p,
                "request_id": "request",
                "reserve_bytes": 1000,
                "inputs": ["first", "second"],
                "risk": "normal",
            },
            "runs.heartbeat": run,
            "runs.reserve_more": {**run, "additional_bytes": 200},
            "runs.finish": {**run, "status": "succeeded"},
            "runs.reconcile": {**run, "status": "unknown"},
            "outputs.stage": {**run, "name": "输出", "kind": "result"},
            "outputs.pending": run,
            "outputs.abort": {**p, "stage_id": "staged"},
            "outputs.commit": {**p, "stage_id": "staged", "request_id": "request"},
            "retention.pin": asset,
            "retention.release": asset,
            "retention.explain": asset,
            "retention.attest": {**asset, "proof": "synthetic"},
            "maintenance.plan": p,
            "maintenance.status": p,
            "maintenance.quarantine": asset,
            "maintenance.restore": asset,
            "maintenance.sweep": p,
            "maintenance.preserve": {**p, "request_id": "request"},
            "handoffs.prepare": {**run, "backend": "ssh", "target": "lab", "attempt_id": "attempt"},
            "handoffs.preserve": {**p, "handoff_id": "abc", "reason": "unavailable"},
            "handoffs.record": {**p, "handoff_id": "abc", "status": "completed", "receipt": "0" * 64},
            "handoffs.receive": {**p, "handoff_id": "abc", **incoming},
            "budget.status": p,
            "audit.list": p,
        }
        for operation, params in args.items():
            with self.subTest(operation=operation):
                group, method = operation.split(".")
                response = getattr(getattr(self.client, group), method)(**params)
                self.assertEqual(response["verb"], "POST")
                self.assertEqual(response["type"], "application/json")
                self.assertEqual(response["marker"], "1")
                self.assertTrue(response["token_valid"])
                self.assertEqual(response["path"], "/api/v1/" + operation)
                self.assertEqual(response["params"], params)
                argv = [group, method.replace("_", "-")]
                for key, value in params.items():
                    if value is False:
                        argv.append("--resume")
                        continue
                    argv.append("--" + key.replace("_", "-"))
                    if isinstance(value, list):
                        argv.extend(value)
                    elif isinstance(value, dict):
                        argv.append(json.dumps(value))
                    elif value is not True:
                        argv.append(str(value))
                self.assertEqual(self.cli(*argv, "--json"), response)

    def test_defaults_and_paths(self):
        self.assertEqual(
            self.client.projects.register("test")["params"], {"project_id": "test", "name": ""}
        )
        result = self.client.assets.import_tree("test", "data", Path("test/incoming"), "req")
        self.assertEqual(result["params"]["source"], "test/incoming")
        self.assertFalse(result["params"]["public"])
        self.assertEqual(self.cli("policy", "pause")["params"], {"paused": True})
        self.assertEqual(self.cli("audit", "list")["params"], {"project_id": ""})
        self.assertEqual(
            self.cli("policy", "preview", "--changes", "-", stdin='{"auto_quarantine": false}')[
                "params"
            ],
            {"project_id": "", "changes": {"auto_quarantine": False}},
        )
        self.assertEqual(self.client.runs.begin("test", "req", 1024)["params"]["inputs"], [])

    def test_rejects_untrusted_url_or_headers(self):
        for url in (
            "https://127.0.0.1",
            "http://example.com",
            "http://127.0.0.1.evil.invalid",
            "http://127.0.0.1@evil.invalid",
            "http://localhost/#fragment",
            "http://localhost:0",
            "http://localhost:65536",
            "http://localhost\n",
            "http://[::2]:8000",
        ):
            with self.subTest(url=url), self.assertRaises(HBDataError) as exc:
                Client(url, _TOKEN)
            self.assertEqual(exc.exception.code, "INVALID_URL")
        for token in ("", "token\r\nfoo", "bad token"):
            with self.assertRaises(HBDataError):
                Client(self.url, token)
        with self.assertRaises(HBDataError):
            Client(self.url, _TOKEN, timeout=float("inf"))
        with self.assertRaises(HBDataError):
            self.client.call("../path", {})
        with self.assertRaises(HBDataError):
            self.client.call("test.call", {"bad": float("nan")})

    def test_structured_error_and_redirect(self):
        before = len(self.server.requests)
        for operation, code, status in (
            ("test.redirect", "REDIRECT_REFUSED", 307),
            ("test.forbidden", "DENIED", 403),
            ("test.invalid", "INVALID_RESPONSE", 200),
        ):
            with self.assertRaises(HBDataError) as exc:
                self.client.call(operation, {})
            self.assertEqual(exc.exception.code, code)
            self.assertEqual(exc.exception.status, status)
            if status == 403:
                self.assertEqual(exc.exception.details["role"], "owner")
        self.assertEqual(len(self.server.requests), before + 3)

    def test_timeout_is_not_retried(self):
        with (
            patch("http.client.HTTPConnection.request", side_effect=TimeoutError) as request,
            self.assertRaises(HBDataError) as exc,
        ):
            self.client.projects.token("test")
        self.assertEqual(request.call_count, 1)
        self.assertEqual(exc.exception.code, "TIMEOUT")
        self.assertTrue(exc.exception.details["may_have_committed"])

    def test_cli_errors_and_no_implicit_server_root(self):
        for args in (
            ["serve"],
            ["serve", "--root", ""],
            ["policies", "preview", "--changes", "[]"],
            ["projects", "register", "--project-i", "test"],
            ["manifest", "--source", ""],
        ):
            result = self.cli(*args, expected=2)
            self.assertEqual(result["error"]["code"], "CLI_USAGE")
        self.assertEqual(self.cli("overview", token="", expected=1)["error"]["code"], "INVALID_TOKEN")

    def test_manifest_is_local(self):
        data = {"schema": 1, "digest": "0" * 64, "bytes": 9, "files": [{}], "directories": []}
        before = len(self.server.requests)
        with patch("hbdata.storage.scan", return_value=data) as scan:
            summary = self.cli("manifest", "--source", "fixture", token="")
            scan.assert_called_once_with(Path("fixture"))
            self.assertEqual(summary["file_count"], 1)
            self.assertEqual(summary["digest"], data["digest"])
            self.assertEqual(self.cli("manifest", "--source", "fixture", "--full", token=""), data)
        self.assertEqual(len(self.server.requests), before)
