# HBData 0.2.0

## 已有项目的被动监控

使用独立的监控管理台查看本机项目、关联目录、预算预警与用量历史。启动器仅在本机回环地址提供服务，无需改动被观察项目。首次扫描后自动建立提醒额度，后续按目录事件复测并定期全量对账。详见 [被动监控说明](docs/passive.md)。

```sh
.venv/bin/python -IB -m hbdata.monitor open
```

Linux / WSL2 节点可使用 [用户级服务](deploy/hbdata-monitor.service) 持续采样，并通过 SSH 接入 HBDaily。参见 [部署和连接说明](docs/passive.md#linux-与-wsl2-节点)。

## 统一存储开发预览

以下内容说明原有的受管存储测试环境，与上述真实监控数据分开。受管操作仅限隔离样本。

HBData 将本机项目的数据版本、工作目录、空间预留与交接回执放入同一套账本。这个开发预览版供**可信本机、隔离样本**使用。已提供 Web 管理台、Python SDK、命令行、文件存储、离线备份与恢复。当前没有永久删除接口、后台清扫任务或常驻服务。

## 先看合成示例

已经准备好环境的本机可以直接从项目目录运行以下命令，浏览器会自动打开。随附的 macOS 启动器执行同一个脚本。

```sh
cd "$HOME/projects/hbdata"
.venv/bin/python scripts/preview.py
```

首次启动在 `.lab/preview` 创建 3 个示例项目、8 个版本、3 次本机运行和 1 条模拟交接。为展示预算提醒，每个示例项目使用 1 MiB 的小额度。全机空闲量来自实际磁盘。示例没有远程作业，也不会扫描其他仓库。关闭终端服务后保留示例，下次打开可继续检查。

在「项目预算」查看接近上限的训练回放示例，在「资产版本」查看其输入和结果，再到「策略配置」预览变更。未确认的预览不会生效。按 Ctrl+C 停止服务。示例进程使用临时管理员凭据，关闭后失效。重载页面后如需重新登录，重新运行启动器即可。

## 在单独环境中安装

建议用 Python 3.12 启动本机服务。SDK 和 CLI 使用标准库，可在 Python 3.10 至 3.13 的项目环境独立安装。源码归档和 wheel 均包含构建好的管理台。

```sh
uv sync --locked --extra server --python 3.12
.venv/bin/python scripts/preview.py
```

若只需要下游客户端，在该项目的独立环境安装随附的 wheel 即可。

```sh
python -m pip install /path/to/hbdata-0.2.0-py3-none-any.whl
```

## 正式接口的本机测试方式

使用独立的新目录。服务仅绑定 127.0.0.1。交互式终端中的管理链接及根目录中的 `admin.token` 具有管理权限，不要转发、写进项目仓库或传给下游程序。下游使用登记后单独签发的项目令牌。

```sh
mkdir -p .lab
.venv/bin/hbdata serve --root "$PWD/.lab/sdk-example" --port 8765
```

打开第二个终端，在同一项目根目录执行合成示例。它会创建一个独立项目，将 2、3、5 相加，重复提交同一结果并从固定版本核验总和为 10。

```sh
HBDATA_TOKEN="$(cat .lab/sdk-example/admin.token)" .venv/bin/python examples/synthetic.py
```

| 资料 | 可以核对的内容 |
|---|---|
| [SDK 与 CLI](docs/sdk.md) | 项目凭据、登记、版本、任务、暂存与发布、交接、权限、异常处理 |
| [管理台](web/README.md) | 本地访问、浏览器测试、前端构建 |
| [存储验证](docs/benchmarks.md) | 复制与写时复制的实占、时间和完整性对照 |
| [离线备份与恢复](docs/recovery.md) | 独立副本、恢复验证、权限与令牌保护 |
| [实现范围和限制](docs/status.md) | 计量口径、未完成的生产条件和后续工作 |

## 开发验证

```sh
.venv/bin/python -m pytest -q
.venv/bin/ruff check src tests examples benchmarks scripts
.venv/bin/ruff format --check src tests examples benchmarks scripts
uv build --wheel
```

浏览器测试见管理台说明。每轮测试在 `.lab/` 或 `web/.lab/` 下创建新的样本并保留。原始目录、原始数据和已发布对象没有清理命令。基准测试会增加实际占用，请先看容量要求。
