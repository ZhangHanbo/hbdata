"""HBData CLI. SDK signatures drive the available flags and defaults."""

from __future__ import annotations

import argparse
import inspect
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from . import client as sdk

# The command list is intentionally closed. No user-supplied RPC path or method
# is ever resolved as an arbitrary Python attribute.
_GROUPS = (
    ("projects", sdk.Projects, ["project"]),
    ("policies", sdk.Policies, ["policy"]),
    ("assets", sdk.Assets, ["asset"]),
    ("runs", sdk.Runs, ["run"]),
    ("outputs", sdk.Outputs, ["output"]),
    ("retention", sdk.Retention, []),
    ("maintenance", sdk.Maintenance, []),
    ("handoffs", sdk.Handoffs, ["handoff"]),
    ("budget", sdk.Budget, []),
    ("audit", sdk.Audit, []),
)


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, message: str) -> None:
        raise sdk.HBDataError("CLI_USAGE", message, {"usage": self.format_usage().strip()})


def _changes(value: str) -> sdk.Result:
    try:
        data = json.loads(sys.stdin.read() if value == "-" else value)
    except ValueError:
        raise argparse.ArgumentTypeError("请提供 JSON 对象或用 - 从标准输入读取。") from None
    if not isinstance(data, dict):
        raise argparse.ArgumentTypeError("变更内容需要 JSON 对象。")
    return data


def _directory(value: str) -> Path:
    if not value.strip():
        raise argparse.ArgumentTypeError("请明确指定非空的目录路径。")
    try:
        return Path(value).expanduser()
    except RuntimeError:
        raise argparse.ArgumentTypeError("无法展开目录路径。") from None


def _port(value: str) -> int:
    number = int(value)
    if not 1 <= number <= 65535:
        raise argparse.ArgumentTypeError("端口范围为 1 至 65535。")
    return number


def _options(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("客户端")
    group.add_argument("--url", default=argparse.SUPPRESS, help="本机地址，默认读取 HBDATA_URL")
    group.add_argument("--timeout", type=float, default=argparse.SUPPRESS, help="请求超时秒数，默认 60")
    group.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出单行 JSON")


def _parameter(parser: argparse.ArgumentParser, field: inspect.Parameter) -> None:
    name = field.name
    flag = "--" + name.replace("_", "-")
    kwargs: dict[str, Any] = {"default": argparse.SUPPRESS, "dest": name}
    if field.default is inspect.Parameter.empty:
        kwargs["required"] = True
    elif isinstance(field.default, bool):
        if name == "paused":
            parser.add_argument(
                "--resume", "--no-paused", action="store_false", help="恢复策略执行", **kwargs
            )
        else:
            parser.add_argument(flag, action="store_true", help="默认关闭", **kwargs)
        return
    elif field.default not in ("", None):
        kwargs["help"] = f"默认 {field.default}"
    if name == "inputs":
        parser.add_argument(flag, "--input", action="extend", nargs="+", metavar="VERSION_ID", **kwargs)
        return
    if name == "changes":
        kwargs.update(type=_changes, help="变更内容的 JSON 对象，传 - 从标准输入读取")
    elif name.endswith("_bytes"):
        kwargs.update(type=int, help="单位为字节")
    elif name == "source":
        kwargs.update(help="项目收件目录下的子目录")
    elif name == "request_id":
        kwargs.update(help="本次操作的唯一标识。重试同一次操作时复用")
    parser.add_argument(flag, **kwargs)


def _parser() -> _Parser:
    parser = _Parser(prog="hbdata", description="HBData 本地数据管理。请用 HBDATA_TOKEN 提供令牌。")
    _options(parser)
    groups = parser.add_subparsers(required=True, metavar="COMMAND")
    server = groups.add_parser("serve", help="启动本机服务，需要服务端依赖")
    server.add_argument("--root", type=_directory, required=True, help="仅供 HBData 使用的独立数据目录")
    server.add_argument("--port", type=_port, default=sdk.DEFAULT_PORT, help="本机监听端口")
    server.set_defaults(group="serve")
    manifest = groups.add_parser("manifest", help="只读扫描指定本机目录，计算交接所需的清单摘要")
    manifest.add_argument("--source", type=_directory, required=True, help="明确指定已冻结的普通目录")
    manifest.add_argument("--full", action="store_true", help="附上全部相对路径和文件摘要")
    manifest.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="输出单行 JSON"
    )
    manifest.set_defaults(group="manifest")
    overview = groups.add_parser("overview", help=sdk.Client.overview.__doc__)
    _options(overview)
    overview.set_defaults(group="overview")
    for group, namespace, aliases in _GROUPS:
        sub = groups.add_parser(group, aliases=aliases, help=namespace.__doc__)
        actions = sub.add_subparsers(required=True, metavar="ACTION")
        for method, fn in vars(namespace).items():
            if method.startswith("_") or not inspect.isfunction(fn):
                continue
            action = actions.add_parser(
                method.replace("_", "-"), help=fn.__doc__, description=fn.__doc__
            )
            _options(action)
            fields = [f for f in inspect.signature(fn).parameters.values() if f.name != "self"]
            for field in fields:
                _parameter(action, field)
            action.set_defaults(group=group, method=method, params=[f.name for f in fields])
    return parser


def _dispatch(args: argparse.Namespace) -> sdk.Result:
    if args.group == "manifest":
        from .storage import StorageError, scan

        try:
            manifest = scan(args.source)
        except StorageError as exc:
            raise sdk.HBDataError("MANIFEST_ERROR", str(exc)) from None
        if args.full:
            return manifest
        return {
            "schema": manifest["schema"],
            "digest": manifest["digest"],
            "bytes": manifest["bytes"],
            "file_count": len(manifest["files"]),
        }
    client = sdk.Client(base_url=getattr(args, "url", None), timeout=getattr(args, "timeout", 60.0))
    if args.group == "overview":
        return client.overview()
    operation = getattr(getattr(client, args.group), args.method)
    params = {field: vars(args)[field] for field in args.params if field in vars(args)}
    return operation(**params)


def main(argv: Sequence[str] | None = None) -> int:
    try:
        args = _parser().parse_args(argv)
        if args.group == "serve":
            try:
                from .server import serve
            except ImportError as exc:
                raise sdk.HBDataError(
                    "SERVER_UNAVAILABLE",
                    "无法载入 HBData 服务端，请核对安装依赖。",
                    {"module": exc.name},
                ) from None
            serve(args.root, args.port)
            return 0
        data = _dispatch(args)
        print(json.dumps(data, ensure_ascii=False, indent=None if getattr(args, "json", False) else 2))
        return 0
    except sdk.HBDataError as exc:
        print(json.dumps({"error": exc.as_dict()}, ensure_ascii=False), file=sys.stderr)
        return 2 if exc.code == "CLI_USAGE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
