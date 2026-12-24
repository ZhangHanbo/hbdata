# HBData 项目接入指南

Python 3.10–3.13 的客户端只用标准库。安装 `hbdata` 后，`from hbdata import Client, HBDataError`、`hbdata` 和 `python -m hbdata` 共用一套 API。运行本机服务需要安装 `server` 可选依赖，具体步骤见仓库首页。

## 在隔离目录走通一次实验

在已安装服务端与命令行工具的环境中，从仓库根目录打开两个终端。第一个终端启动本机测试服务。若示例名称已用于其他用途，请换用新的空目录。

```bash
mkdir -p .lab
hbdata serve --root "$PWD/.lab/sdk-example" --port 8765
```

第二个终端使用相同工作目录。以下调用只在单个进程及其子进程中提供管理员令牌。不要开启 Shell 调试回显，也不要把管理员令牌写入代码、命令参数或日志。

```bash
export HBDATA_URL=http://127.0.0.1:8765
HBDATA_TOKEN="$(cat .lab/sdk-example/admin.token)" python examples/synthetic.py
HBDATA_TOKEN="$(cat .lab/sdk-example/admin.token)" bash examples/synthetic.sh
```

[Python 示例](../examples/synthetic.py)每次新建一个合成项目。它用项目令牌导入三个数字、启动任务、发布求和结果、重复提交同一请求，然后单独取回输出并验证总和为 10。[Shell 示例](../examples/synthetic.sh)演示登记、导入、验证和预算查询。两个示例都会保留实验、版本和回执。只有在隔离的测试服务上运行这些示例。

## 在下游项目中接入

管理员调用 `projects.register` 登记项目，妥善交付响应中的项目令牌。下游进程只接收自己的 `HBDATA_TOKEN`。项目令牌丢失时由管理员用 `projects.token` 轮换，原令牌随即失效。这两个接口会返回敏感信息，避免直接记录原始响应。

```python
from pathlib import Path

from hbdata import Client

api = Client(timeout=60)
project = "demo"
quota = api.budget.status(project)
inbox = Path(quota["inbox"])
print(quota["available_bytes"])
```

把本次要发布的完整输入放在 `inbox` 下的独立子目录，等所有写入者结束后再导入。首次导入前明确数据归属和授权。不要把现有仓库、活动数据库或正在写入的目录直接作为输入。扫描拒绝越界路径、软链接、硬链接、特殊文件和易冲突的文件名。服务不会替调用方清空收件目录。

```python
# 假设经过核对的数据位于 inbox / "batch-001"。
asset = api.assets.import_tree(project, "samples", "batch-001", request_id="import-001")
version_id = asset["version_id"]
api.assets.verify(project, version_id)
view = api.assets.materialize(project, version_id, request_id="view-001")
input_path = Path(view["path"])
```

数据类别可选 `dataset`、`raw`、`model`、`evidence`、`result`、`temp`、`cache`、`intermediate`。默认导入私有 `dataset`。公共库只接受经授权的 `dataset` 与 `model`。相同摘要不会自动赋予另一个项目读取权限。每次调用应保留版本号，后续运行只依赖固定版本。只读副本适合现有仿真器直接消费，确需修改时再使用 `writable=True`。

### 任务、预算与输出

```python
run = api.runs.begin(
    project, request_id="run-001", reserve_bytes=64 * 1024**2, inputs=[version_id]
)
run_id = run["run_id"]
frozen_input = Path(run["inputs"][version_id])
work = Path(run["work"])
output = Path(run["output"])
# 将 output 交给已获准的写入者，等待完整输出并关闭所有文件。
api.runs.heartbeat(project, run_id)
stage = api.outputs.stage(project, run_id, "scores", request_id="stage-001")
published = api.outputs.commit(project, stage["stage_id"], request_id="commit-001")
api.assets.verify(project, published["version_id"])
api.runs.finish(project, run_id, status="succeeded")
```

任务已为每个固定输入生成只读路径，无需额外调用 `materialize`。可在 `work` 中计算，准备公开为本项目版本的内容放入 `output`。

`reserve_bytes` 是峰值预留，单位为字节。准备扩大写入前先调用 `runs.reserve_more` 追加额度。超过项目预算或全机保护底线会收到拒绝。普通工作区中的直接写入无法靠 SDK 硬性拦截。在缺少经过验证的强制隔离时，`risk="high"` 的任务会被拒绝。

若暂存时未收到回执，用相同的 `request_id` 重试即可取回已保存的编号。旧客户端未传编号时，同一任务、名称、类别和摘要对应的未结算记录会复用。可用 `api.outputs.pending(project, run_id)["items"]` 或 `hbdata outputs pending --project-id demo --run-id RUN_ID` 找回未结算记录，重启后仍能查询。请求编号与当时的暂存回执绑定，主动取消之后如需重新暂存请使用新编号。

`outputs.stage` 对整个输出目录生成暂存记录。从暂存到提交期间不要修改输出。明确中止时用 `outputs.abort`，随后按真实情况结束任务。任务终态为 `succeeded`、`failed` 或 `cancelled`。状态未明时保留现场并核对 `unknown` 任务，由管理员通过 `runs.reconcile` 对账。确认原进程仍在运行时使用 `running`。不要在请求超时后无条件标为成功或失败。

### 远程交接

1. 调用 `handoffs.prepare(project_id, run_id, backend, target, attempt_id)`。执行器为 `ssh` 或 `inspire`。只传目标别名和原任务尝试号。作业调度及文件传输仍由已有工具负责。
2. 调用 `handoffs.record` 记录 `submitted`、`running`、`unknown`、`completed`、`partial` 或 `failed`。提交后断线时先核实原尝试，避免重复运行。
3. 由结果生产方在已冻结的完整结果目录上运行 `hbdata manifest --source "$RESULT_DIR" --json`。此命令仅读取明确指定的本地目录，无需服务或令牌。默认输出清单版本、摘要、字节数和文件数。`--full` 会包含相对路径和每个文件的摘要，应按数据权限保护。
4. 通过可信渠道取得生产方的完整清单摘要。在 `completed` 或 `partial` 状态下将该摘要作为 `receipt`，可以带 `sha256:` 前缀。不要用本机刚收到的半包计算预期摘要。文件内容、相对路径、空目录和可执行标志都会影响清单。
5. 由原有传输工具把结果放入本机项目收件目录的子目录，再调用 `handoffs.receive`。缺失内容先补传。保留交接编号和原始回执以核对冲突。此流程不会替项目登录远端或管理远端空间。

若已向结果生产方核实交接无法完成，管理员可调用 `api.handoffs.preserve(project, handoff_id, reason="已核实的具体原因")`。封存是终态，保留原始回执与核实记录，不把远程结果标为已接收。相关任务只能按实际情况结算为失败或取消。

### 策略与生命周期

`policies.effective` 可查询生效配置。管理员可用 `policies.preview({"cache_days": 45}, project_id="demo")` 查看变更。核对作用范围、旧值、新值和到期时间之后，才调用 `policies.confirm(preview_id)`。预览最多有效 15 分钟，在其他策略变更后须重新核对。省略项目编号代表全局模板。全局模板决定项目自动隔离的上限。

| 范围 | 可预览字段 |
| --- | --- |
| 全局及单个项目 | `temp_days`、`cache_days`、`intermediate_days`、`quarantine_days`、`auto_quarantine` |
| 仅全局 | `floor_bytes`、`default_limit_bytes`、`public_limit_bytes` |
| 仅单个项目 | `limit_bytes` |

全局与项目的保留期均为 1 至 36,500 的整数天数。单个项目无法开启全局已关闭的自动隔离。全局变更预览列出相关项目，新登记的项目自动继承已确认的模板。

普通项目用 `retention.pin` 保留私有版本，`retention.release` 解除这项保护。`retention.explain` 与 `maintenance.plan` 解释阻塞原因。到期、解除固定、人工记录重建依据均不能单独触发隔离。管理员核验再生能力后才可用 `retention.attest` 登记证据。只有 `temp`、`cache`、`intermediate` 三类可能进入隔离候选。工作副本、任务引用和未核实操作等仍会阻止隔离。

管理员可通过 `maintenance.quarantine` 隔离合格版本，或在已确认自动隔离的策略下调用一次 `maintenance.sweep`。使用 `policies.pause()` 暂停维护。隔离期间保留内容并继续计费。通过 `maintenance.status` 核对隔离项和中断请求，`maintenance.restore` 用于恢复。对核对过的中断写入，管理员可调用 `maintenance.preserve(project_id, request_id)` 将未发布的现场封存。原预留按保守上限转为已用，旧请求号不可重用，内容不会对消费者可见。确认来源后才可使用新请求号提交。当前接口不提供永久删除能力。

## 权限

| 身份 | 可以执行的操作 |
| --- | --- |
| 项目令牌 | 查询自身项目和公共版本，导入私有内容，运行与交接任务，发布输出，管理本项目的保留关系，读取项目策略、预算、审计和维护计划 |
| 管理员令牌 | 以上操作，以及登记和轮换项目、公共库准入、策略预览和确认、暂停或恢复维护、任务对账、重建证据登记、隔离与恢复 |

## Python 与命令行对照

`Client(base_url=None, token=None, *, timeout=60)` 默认使用环境变量 `HBDATA_URL` 和 `HBDATA_TOKEN`。默认地址为 `http://127.0.0.1:8765`。客户端只访问回环 HTTP 地址，忽略代理、拒绝重定向。令牌用于本机服务授权。同一系统账户下的直接文件访问仍需依赖操作系统权限边界。

| Python 调用 | CLI 命令或子命令 |
| --- | --- |
| `overview()` | `overview` |
| `projects` | `register`、`token` |
| `policies` | `effective`、`preview`、`confirm`、`pause` |
| `assets` | `import-tree`、`resolve`、`verify`、`materialize` |
| `runs` | `begin`、`heartbeat`、`reserve-more`、`finish`、`reconcile` |
| `outputs` | `stage`、`pending`、`commit`、`abort` |
| `retention` | `pin`、`release`、`explain`、`attest` |
| `maintenance` | `plan`、`status`、`quarantine`、`restore`、`sweep`、`preserve` |
| `handoffs` | `prepare`、`record`、`receive`、`preserve` |
| `budget.status`、`audit.list` | `budget status`、`audit list` |

命令及参数名把 Python 下划线换成短横线。布尔开关使用 `--writable`、`--public`。恢复维护使用 `policies pause --resume`。列表使用 `--inputs v1 v2`。策略预览可用 `--changes -` 从标准输入读取 JSON。用 `--help` 查看每个操作的必填项。

```bash
hbdata --json budget status --project-id demo
hbdata --json maintenance plan --project-id demo
hbdata --json policies effective --project-id demo
hbdata runs begin --help
```

### 错误与重试

客户端成功时返回字典。CLI 的标准输出为 JSON，`--json` 输出单行。失败时向标准错误写出包含 `error.code`、`error.message` 和 `error.details` 的对象。退出码 0 代表成功，1 代表请求或环境错误，2 代表 CLI 参数错误。

```python
from hbdata import HBDataError

try:
    quota = api.budget.status(project)
except HBDataError as error:
    print(error.code, error.status, error.message)
    raise
```

- 导入、取得工作副本、开始任务、暂存与提交输出、接收结果时，先把稳定的 `request_id` 存在调用方的任务记录里。同一项目内每项新操作使用不同编号。同一操作重试时保持编号、参数和输入内容相同。标识以英文字母或数字开头，后续可含字母、数字、点、下划线和短横线，总长不超过 96。
- 客户端不自动重发。请求超时、断开连接或返回格式异常时，写操作可能已经落地。先查任务、`audit.list`、`maintenance.status` 或已知版本，尤其不要盲目重发追加额度、轮换令牌、策略确认等没有请求编号的操作。
- `busy` 表示项目正在处理互斥操作或并发校验已达上限。稍后重试时保留原请求号，避免重复写入。
- `overview()` 的 `project_errors` 列出无法读取的项目与错误码。受影响的项目不会按零占用展示，其他项目仍可查询。
- `integrity` 可能意味着已登记对象缺失或不匹配。先核对账本、原始材料和可信备份。重复导入不会以零新增空间代价自动重建缺失的对象。
- `quota` 和 `disk_floor` 分别表示归属方额度或全机余量不足。查看 `details` 中可用、申请和短缺字节数。先减小批次或申请调整配置。勿绕过限额。
- 请求体上限为 64 KiB。底层协议通过 `GET /api/v1/overview` 和 `POST /api/v1/<组名>.<方法名>` 传递 JSON 对象。POST 使用原 Python 下划线名称、`Content-Type: application/json` 和 `X-HBData-Request: 1`。两类请求都需 `Authorization: Bearer <token>`。授权和校验由服务端执行。
