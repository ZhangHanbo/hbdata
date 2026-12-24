"""Synchronous, standard-library client for a local HBData service."""

from __future__ import annotations

import http.client
import json
import math
import os
import re
from pathlib import Path
from typing import Any

Result = dict[str, Any]

DEFAULT_PORT = 8765
DEFAULT_URL = f"http://127.0.0.1:{DEFAULT_PORT}"


class HBDataError(Exception):
    """Service and transport errors. Code is stable, message is for display."""

    def __init__(
        self,
        code: str,
        message: str,
        details: Result | None = None,
        *,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}
        self.status = status

    def as_dict(self) -> Result:
        return {"code": self.code, "message": self.message, "details": self.details}


def _endpoint(url: str) -> tuple[str, int]:
    # Strictly parse a bare origin. Never send a capability to a DNS resolver,
    # credentials in a URL, a forward proxy or a redirect target.
    match = re.fullmatch(
        r"http://(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?/?",
        url,
        flags=re.ASCII | re.IGNORECASE,
    )
    if match:
        port = int(match.group(2) or "80")
        if 1 <= port <= 65535:
            return ("::1" if match.group(1) == "[::1]" else "127.0.0.1", port)
    raise HBDataError("INVALID_URL", "仅支持本机 HTTP 地址，例如 " + DEFAULT_URL)


def _encode(value: Any) -> str:
    if isinstance(value, Path):
        return str(value)
    raise TypeError("unsupported JSON type")


def _parse_response(response: http.client.HTTPResponse) -> Result:
    status = response.status
    if 300 <= status < 400:
        raise HBDataError("REDIRECT_REFUSED", "已拒绝 HTTP 重定向。", status=status)
    try:
        data = json.loads(response.read().decode("utf-8"))
    except ValueError:
        data = None
    if isinstance(data, dict):
        error = data.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            details = error.get("details")
            raise HBDataError(
                error["code"],
                str(error.get("message") or error["code"]),
                details if isinstance(details, dict) else {},
                status=status,
            )
        if 200 <= status < 300:
            return data
    raise HBDataError(
        "INVALID_RESPONSE",
        f"HBData 服务未返回预期的 JSON 对象（HTTP {status}）。请检查服务地址和版本。",
        status=status,
    )


class _Namespace:
    def __init__(self, client: Client) -> None:
        self._client = client

    def _post(self, operation: str, **arguments: Any) -> Result:
        return self._client.call(operation, {k: v for k, v in arguments.items() if v is not None})


class Client:
    """Local API v1 client. Empty configuration defaults to HBDATA_URL and HBDATA_TOKEN."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        timeout: float = 60,
    ) -> None:
        self._host, self._port = _endpoint(
            os.environ.get("HBDATA_URL", DEFAULT_URL) if base_url is None else base_url
        )
        if token is None:
            token = os.environ.get("HBDATA_TOKEN", "")
        if not re.fullmatch(r"[!-~]+", token):
            raise HBDataError("INVALID_TOKEN", "请设置有效的 HBDATA_TOKEN，或通过 SDK 提供 token。")
        if not math.isfinite(timeout) or timeout <= 0:
            raise HBDataError("INVALID_TIMEOUT", "超时秒数须为有限正数。")
        self._token = token
        self._timeout = timeout
        self.projects = Projects(self)
        self.policies = Policies(self)
        self.assets = Assets(self)
        self.runs = Runs(self)
        self.outputs = Outputs(self)
        self.retention = Retention(self)
        self.maintenance = Maintenance(self)
        self.handoffs = Handoffs(self)
        self.budget = Budget(self)
        self.audit = Audit(self)

    def overview(self) -> Result:
        """查看令牌可见的用量、项目、任务和审计信息。"""
        return self._request("overview", None)

    def call(self, operation: str, payload: Result) -> Result:
        """POST a v1 operation once. A timeout doesn't mean a write failed."""
        if not re.fullmatch(r"[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*", operation):
            raise HBDataError("INVALID_OPERATION", "操作名须形如 projects.register。")
        if not isinstance(payload, dict):
            raise HBDataError("INVALID_ARGUMENT", "请求参数须为 JSON 对象。")
        try:
            body = json.dumps(payload, default=_encode, allow_nan=False).encode()
        except (ValueError, TypeError):
            raise HBDataError("INVALID_ARGUMENT", "请求参数不能编码为 JSON。") from None
        return self._request(operation, body)

    def _request(self, operation: str, body: bytes | None) -> Result:
        # A fresh local socket per request keeps concurrent calls independent.
        conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json"}
        if body is not None:
            headers.update({"X-HBData-Request": "1", "Content-Type": "application/json"})
        try:
            conn.request("GET" if body is None else "POST", f"/api/v1/{operation}", body, headers)
            return _parse_response(conn.getresponse())
        except (http.client.HTTPException, OSError) as exc:
            message = "本机请求超时。" if isinstance(exc, TimeoutError) else "无法完成本机请求。"
            if body is not None:
                message += "操作可能已提交，请先核对回执。"
            raise HBDataError(
                "TIMEOUT" if isinstance(exc, TimeoutError) else "TRANSPORT_ERROR",
                message,
                {"operation": operation, "may_have_committed": body is not None},
            ) from None
        finally:
            conn.close()


class Projects(_Namespace):
    """项目登记与令牌。"""

    def register(self, project_id: str, name: str = "", limit_bytes: int | None = None) -> Result:
        """登记项目并取得令牌和收件目录。"""
        return self._post(
            "projects.register", project_id=project_id, name=name, limit_bytes=limit_bytes
        )

    def token(self, project_id: str) -> Result:
        """轮换项目令牌，旧令牌随即失效。"""
        return self._post("projects.token", project_id=project_id)


class Policies(_Namespace):
    """策略预览、确认与暂停。"""

    def effective(self, project_id: str = "") -> Result:
        """读取当前生效的全局或项目策略。"""
        return self._post("policies.effective", project_id=project_id)

    def preview(self, changes: Result, project_id: str = "") -> Result:
        """预览全局或项目策略变更，返回待确认的预览编号。"""
        return self._post("policies.preview", changes=changes, project_id=project_id)

    def confirm(self, preview_id: str) -> Result:
        """确认一份已核对的策略预览。"""
        return self._post("policies.confirm", preview_id=preview_id)

    def pause(self, paused: bool = True) -> Result:
        """暂停或恢复策略执行。"""
        return self._post("policies.pause", paused=paused)


class Assets(_Namespace):
    """导入、解析、验证和取用固定版本。"""

    def import_tree(
        self,
        project_id: str,
        name: str,
        source: str | Path,
        request_id: str,
        kind: str = "dataset",
        public: bool = False,
    ) -> Result:
        """导入项目收件目录下的子目录，默认按项目私有版本登记。"""
        return self._post(
            "assets.import_tree",
            project_id=project_id,
            name=name,
            source=source,
            request_id=request_id,
            kind=kind,
            public=public,
        )

    def resolve(self, project_id: str, version_id: str) -> Result:
        """获取固定版本的信息。"""
        return self._post("assets.resolve", project_id=project_id, version_id=version_id)

    def verify(self, project_id: str, version_id: str) -> Result:
        """按清单核验版本内容。"""
        return self._post("assets.verify", project_id=project_id, version_id=version_id)

    def materialize(
        self, project_id: str, version_id: str, request_id: str, writable: bool = False
    ) -> Result:
        """为固定版本生成本机路径。需要可写副本时显式开启 writable。"""
        return self._post(
            "assets.materialize",
            project_id=project_id,
            version_id=version_id,
            request_id=request_id,
            writable=writable,
        )


class Runs(_Namespace):
    """任务工作区与预算预留。"""

    def begin(
        self,
        project_id: str,
        request_id: str,
        reserve_bytes: int,
        inputs: list[str] | None = None,
        risk: str = "normal",
    ) -> Result:
        """申请峰值空间并启动任务。inputs 是固定版本编号的列表。"""
        return self._post(
            "runs.begin",
            project_id=project_id,
            request_id=request_id,
            reserve_bytes=reserve_bytes,
            inputs=[] if inputs is None else inputs,
            risk=risk,
        )

    def heartbeat(self, project_id: str, run_id: str) -> Result:
        """报告任务仍在运行。"""
        return self._post("runs.heartbeat", project_id=project_id, run_id=run_id)

    def reserve_more(self, project_id: str, run_id: str, additional_bytes: int) -> Result:
        """为在途任务申请额外字节。"""
        return self._post(
            "runs.reserve_more",
            project_id=project_id,
            run_id=run_id,
            additional_bytes=additional_bytes,
        )

    def finish(self, project_id: str, run_id: str, status: str = "succeeded") -> Result:
        """记录任务终态并结算。"""
        return self._post("runs.finish", project_id=project_id, run_id=run_id, status=status)

    def reconcile(self, project_id: str, run_id: str, status: str) -> Result:
        """核实任务真实状态后再对账。"""
        return self._post("runs.reconcile", project_id=project_id, run_id=run_id, status=status)


class Outputs(_Namespace):
    """暂存和提交任务产物。"""

    def stage(
        self,
        project_id: str,
        run_id: str,
        name: str,
        kind: str = "result",
        request_id: str | None = None,
    ) -> Result:
        """为整个任务输出目录生成暂存记录，重试请复用请求号。"""
        return self._post(
            "outputs.stage",
            project_id=project_id,
            run_id=run_id,
            name=name,
            kind=kind,
            request_id=request_id,
        )

    def pending(self, project_id: str, run_id: str) -> Result:
        """查询未结算的暂存编号和摘要，支持重启后找回。"""
        return self._post("outputs.pending", project_id=project_id, run_id=run_id)

    def commit(self, project_id: str, stage_id: str, request_id: str) -> Result:
        """提交暂存的输出，取得固定版本。"""
        return self._post(
            "outputs.commit", project_id=project_id, stage_id=stage_id, request_id=request_id
        )

    def abort(self, project_id: str, stage_id: str) -> Result:
        """中止本次暂存。"""
        return self._post("outputs.abort", project_id=project_id, stage_id=stage_id)


class Retention(_Namespace):
    """保留关系与重建证据。"""

    def pin(self, project_id: str, version_id: str) -> Result:
        """为本项目保留版本。"""
        return self._post("retention.pin", project_id=project_id, version_id=version_id)

    def release(self, project_id: str, version_id: str) -> Result:
        """解除本项目的保留关系，其他项目的保护继续有效。"""
        return self._post("retention.release", project_id=project_id, version_id=version_id)

    def explain(self, project_id: str, version_id: str) -> Result:
        """查询保留原因与依赖。"""
        return self._post("retention.explain", project_id=project_id, version_id=version_id)

    def attest(self, project_id: str, version_id: str, proof: str) -> Result:
        """管理员记录已核实的重建或副本证据。"""
        return self._post("retention.attest", project_id=project_id, version_id=version_id, proof=proof)


class Maintenance(_Namespace):
    """生命周期计划、受控隔离与恢复。"""

    def plan(self, project_id: str) -> Result:
        """预览候选项和阻塞条件。"""
        return self._post("maintenance.plan", project_id=project_id)

    def status(self, project_id: str) -> Result:
        """查看当前隔离与恢复状态。"""
        return self._post("maintenance.status", project_id=project_id)

    def quarantine(self, project_id: str, version_id: str) -> Result:
        """按生效策略隔离一个版本。"""
        return self._post("maintenance.quarantine", project_id=project_id, version_id=version_id)

    def restore(self, project_id: str, version_id: str) -> Result:
        """恢复隔离的版本。"""
        return self._post("maintenance.restore", project_id=project_id, version_id=version_id)

    def preserve(self, project_id: str, request_id: str) -> Result:
        """管理员核实未发布的中断请求后，将现场按保守额度封存。"""
        return self._post("maintenance.preserve", project_id=project_id, request_id=request_id)

    def sweep(self, project_id: str) -> Result:
        """管理员触发一次已确认的自动隔离策略。"""
        return self._post("maintenance.sweep", project_id=project_id)


class Handoffs(_Namespace):
    """本机记录远程交接和结果接收。"""

    def prepare(
        self, project_id: str, run_id: str, backend: str, target: str, attempt_id: str
    ) -> Result:
        """为远程尝试登记执行器、目标别名与原尝试号。"""
        return self._post(
            "handoffs.prepare",
            project_id=project_id,
            run_id=run_id,
            backend=backend,
            target=target,
            attempt_id=attempt_id,
        )

    def record(self, project_id: str, handoff_id: str, status: str, receipt: str = "") -> Result:
        """登记远程状态。准备接收时一并提供完整清单摘要。"""
        return self._post(
            "handoffs.record",
            project_id=project_id,
            handoff_id=handoff_id,
            status=status,
            receipt=receipt,
        )

    def preserve(self, project_id: str, handoff_id: str, reason: str) -> Result:
        """管理员核实后封存无法继续的交接，保留回执。"""
        return self._post(
            "handoffs.preserve", project_id=project_id, handoff_id=handoff_id, reason=reason
        )

    def receive(
        self,
        project_id: str,
        handoff_id: str,
        source: str | Path,
        name: str,
        request_id: str,
    ) -> Result:
        """核验本机收件目录中的回传数据并登记结果。"""
        return self._post(
            "handoffs.receive",
            project_id=project_id,
            handoff_id=handoff_id,
            source=source,
            name=name,
            request_id=request_id,
        )


class Budget(_Namespace):
    """项目预算。"""

    def status(self, project_id: str) -> Result:
        """读取项目预算、已用量和预留量。"""
        return self._post("budget.status", project_id=project_id)


class Audit(_Namespace):
    """操作记录。"""

    def list(self, project_id: str = "") -> Result:
        """按当前权限查看审计记录，可限定项目。"""
        return self._post("audit.list", project_id=project_id)
