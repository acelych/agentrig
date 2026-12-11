# 三、运行时、执行设施与 CLI 工具

本节涵盖 `Agent`、`AgentResult`、`Status`、`Execution`、`ExecutionResult`、`CliTool` 与 `CliToolResult`。

> `Status` 和 CLI 工具按轮起停遵循[统一执行状态契约](../../AGENT.md#31a-统一执行状态)。

---

## 1. `Agent`

**入口**：`from agentrig import Agent`（定义于 `agentrig/agent.py`）

### 契约

`Agent` 将一份 `AgentConfigBuilder` 物化为可运行的执行主体，同构持有 `AgentConfig`、`Harness` 和 `Execution`。

- **构造方法**
  - `Agent(builder: AgentConfigBuilder, cli_tools: CliTool | Sequence[CliTool] | None = None)`
    只接受 `AgentConfigBuilder`，拒绝直接传入 `AgentConfig`。若传入 `cli_tools`（单个或无重名序列），先通过 `Factory.canExecuteCommands(builder)` 核验命令执行权限（未放开直接抛出 `ValueError`），在 `/tmp` 下创建 `0700` 短路径独占 socket 目录，并在内部克隆蓝图将 `agentrig/clits/` 加入 `PATH` 头部、配置 `AGENTRIG_TOOL` 与内部通信环境变量，以及在 `sandbox` 下合并 `agentrig/clits/`（只读）、`/bin/sh`、Python 只读依赖与可写 socket 目录后再构建 `cfg`（`cfg.builder` 仍保持调用方原始纯净蓝图），随后创建 `Harness` 和 `Execution(cfg)`。任意一步失败时，按逆序关闭已创建对象并将自身标记为已关闭。
- **公开字段**
  - `cfg: AgentConfig`：当前实例独占的运行配置。
  - `exe: Execution`：当前实例独占的进程执行环境。
- **上下文管理器**
  - `__enter__() -> Agent` / `__exit__(...) -> Literal[False]`  
    已关闭或正在关闭时再次进入 `with` 会抛出 `RuntimeError`；退出时保证执行 `close()` 且不吞异常。
- **四套执行入口**（`prompt` 均接受 `Prompt`、字符串或 `(content, files[, skills])` 元组）
  - `run(context: AgentContext, prompt) -> AgentResult`：同步阻塞执行，返回最终结果。
  - `stream(context: AgentContext, prompt) -> Iterator[TurnContext | AgentResult]`：同步流式迭代。每次产出已提交的 `TurnContext`，最后一项一定是 `AgentResult`。提前关闭生成器时会触发取消并回收后台线程。
  - `arun(context: AgentContext, prompt) -> Awaitable[AgentResult]`：异步等待结果；协程被取消时自动触发 `cancel()`。
  - `astream(context: AgentContext, prompt) -> AsyncIterator[TurnContext | AgentResult]`：异步流式迭代；进程终止与线程回收在后台线程完成，不阻塞事件循环。
  - **执行前不变量**：同一实例拒绝重叠执行（抛出 `RuntimeError`）；同时以非阻塞方式获取 `context.lock`，若该 `AgentContext` 正被另一个运行中的 `Agent` 或外部调用方持有则立即抛出 `RuntimeError`；在写入新 `Prompt` 之前先校验 `context.validate()` 并检查 `prompt.id` 未重复，且仅在首个有效输出 `TurnContext` 到达调用方线程时才先追加 `Prompt` 再追加该输出（零输出失败或取消不污染 `context.turns`）；执行结束或任意异常退出时自动释放 `context.lock` 与运行锁。
- **工作区导出与用量**
  - `copyWorkspace(destination: str | Path) -> Path | None`  
    仅当自动创建了临时工作区（`cfg.env.owns_workspace is True` 且 `cfg.env.workspace` 存在）时，将临时工作区复制到 `destination`（保留符号链接）并返回目标 `Path`。运行中或已关闭时调用抛出 `RuntimeError`；目标路径与源工作区重合或互相包含时抛出 `ValueError`；对用户显式提供的工作区发出告警并返回 `None`。
  - `tokenUsage(context: AgentContext, unit: str = "tokens") -> int | None`  
    委托当前 `Harness` 计算实际投影用量；无法准确统计时返回 `None`。运行中或已关闭时调用抛出 `RuntimeError`。
- **取消与关闭**
  - `cancel() -> None`：委托 `exe.cancel()` 置位取消标志并终止活跃进程组。CLI 服务也查询本轮信号，已进入的宿主回调仍由单轮收尾等待。
  - `close() -> None`：运行中调用抛出 `RuntimeError`。依次关闭 Harness、Execution、删除独占 socket 目录、关闭 AgentConfig。工具线程应在本轮 `stop()` 中完成回收。关闭失败保留未释放责任，重试 `close()`；全部释放后幂等。

### 为什么这样设计

- **只接受 `AgentConfigBuilder` 而不接受 `AgentConfig`**：防止两个 `Agent` 共享同一份带独占目录的 `AgentConfig`，避免一个关闭时删掉另一个正在用的临时目录。
- **调用方持有 `AgentContext`**：对话记录独立于 Agent 存续，调用方可在更换模型或产品后继续使用同一段对话。

### 用法

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext, AgentResult, Answer

ctx = AgentContext()
with Agent(AgentConfigBuilder.default()) as agent:
    for item in agent.stream(ctx, "列出当前目录的 Python 文件并说明入口"):
        if isinstance(item, Answer):
            print("回复:", item.content)
        elif isinstance(item, AgentResult):
            print("状态:", item.status.value, "新增轮次:", item.turns)
```

### 使用约定

- 上下文由调用方持有和显式保存，`close()` 回收 Agent 自有资源。
- 会话持续到完成、失败或取消；业务时限、重试和上下文裁剪由调用方决定。
- 每个 Agent 串行执行；并发工作使用多个 Agent。

---

## 2. `AgentResult`

**入口**：`from agentrig import AgentResult`（定义于 `agentrig/utils/result.py`）

### 契约

`AgentResult` 是单次运行的共享可变结果记录，由 `Agent` 创建并交给 `Harness` 更新，最后返回给调用方。

- **构造方法**：`AgentResult()`，初始状态为 `Status.PENDING`。
- **实例属性**
  - `status: Status`：合法子集与转换见[统一执行状态](../../AGENT.md#31a-统一执行状态)。
  - `text: str`：本轮累积的答复文本，初始为空字符串。
  - `error: str | None`：`FAILED`、`REJECTED`、`UNSUPPORTED` 时为非空说明，其余状态为 `None`。
  - `artifacts: dict[str, Path]`：显式登记的产物路径表。
  - `cli_tools: dict[str, CliToolResult]`：本次运行各 `CliTool` 的调用与提交结果表（推荐通过 `MyTool.fetch(result)` 强类型取出）。
  - `context_id: str`：关联的 `AgentContext.id`。
  - `added_turn_ids: tuple[str, ...]`：本次向 `context.turns` 追加的全部轮次 ID，按顺序排列且互不重复。
  - `started: bool`：是否已进入过 `RUNNING`，调用 `markRunning()` 后变为 `True`。
- **只读属性**
  - `complete -> bool`：等价于 `self.status is Status.SUCCEEDED`。
  - `turns -> int`：等价于 `len(self.added_turn_ids)`。
- **更新方法**（均返回 `self`）
  - `markRunning()`：设为 `RUNNING`、清空 `error`、置 `started = True`。
  - `appendText(text: str)`：校验 `str` 后追加到 `text`。
  - `addArtifact(name: str, path: str | Path)`：登记非空名称对应的 `Path`。
  - `setCliTools(results: Mapping[str, CliToolResult])`：校验键名与 `CliToolResult.name` 一致后复制映射，保留各轮记录实例。
  - `markSucceeded()`：设为 `SUCCEEDED`、清空 `error`。
  - `markFailed(error: str)`：要求非空错误说明，设为 `FAILED`。
  - `markCancelled()`：设为 `CANCELLED`、清空 `error`。
  - `markRejected(error: str)`：仅从 `PENDING` 记录未进入会话的准入拒绝，要求非空说明。
  - `markUnsupported(error: str)`：要求非空错误说明，设为 `UNSUPPORTED`。
  - `setContextTurns(context_id: str, turn_ids: tuple[str, ...] | list[str])`：校验非空且无重复后写入关联上下文与新增轮次 ID。

### 为什么这样设计

整个调用链共用同一个 `AgentResult` 实例，这样即便运行中途被取消或出错，之前已经写入的 `text`、`artifacts`、`context_id` 和 `added_turn_ids` 仍然完整保留。`started` 字段则用于区分“前置校验/投影阶段即失败（尚未进入 `RUNNING`）”与“已经启动执行后失败或取消”；至于本轮 `Prompt` 是否写入 `context.turns`，则以是否收到至少一条有效输出 `TurnContext` 为准（可通过 `added_turn_ids` 准确判断）。

### 用法

```python
from agentrig import Status

result = agent.run(ctx, "运行单元测试并总结失败原因")
if result.complete:
    print(result.text)
elif result.status is Status.CANCELLED:
    print(f"已取消，保留了 {result.turns} 条已提交轮次")
else:
    print(f"未完成 ({result.status.value}): {result.error}")
```

### 使用约定

- 控制流依据 `status`，故障诊断读取 `error`。
- `AgentResult` 用于本次调用的结果交付，跨会话对话通过 `AgentContext.save()` 保存。

---

## 3. `Status`

**入口**：`from agentrig import Status`（定义于 `agentrig/utils/misc.py`）

### 契约

闭合 `IntEnum`，成功为零，其余为非零；值的大小不表示优先级。必须显式比较枚举成员，不能用真假值判断。具体对象的合法子集、转换和优先级见[设计契约](../../AGENT.md#31a-统一执行状态)：

| 成员 | 值 | 含义 |
| --- | --- | --- |
| `SUCCEEDED` | `0` | 达到该操作自己的正常完成条件 |
| `FAILED` | `1` | 准备、执行、协议核验或必要清理失败 |
| `CANCELLED` | `2` | 外部取消生效，操作未启动或中止 |
| `TIMEOUT` | `3` | 有界操作由期限触发中止 |
| `REJECTED` | `4` | 准入或授权规则拒绝，未执行 |
| `UNSUPPORTED` | `5` | 产品无法无损表达输入或执行所需能力 |
| `PENDING` | `6` | 刚创建，尚未开始运行 |
| `RUNNING` | `7` | 已开始执行，尚未裁定结果 |

### 为什么这样设计

把 `CANCELLED` 和 `UNSUPPORTED` 从 `FAILED` 里单列出来，上层代码就能直接用枚举分支决定下一步动作（例如遇 `UNSUPPORTED` 时提示更换产品），不必去正则匹配错误文本。

### 用法

```python
from agentrig import Status

match result.status:
    case Status.SUCCEEDED:
        ...
    case Status.CANCELLED:
        ...
    case Status.REJECTED:
        ...
    case Status.UNSUPPORTED:
        ...
    case Status.FAILED:
        ...
```

### 使用约定

`Status` 使用本节列出的固定成员表达执行状态；审批、验收等业务状态由调用方管理。

---

## 4. `Execution`

**入口**：`from agentrig.exec import Execution`（应用层通过 `agent.exe` 访问，定义于 `agentrig/exec/execution.py`）

### 契约

`Execution` 为单个 `Agent` 提供命令执行、进程组级取消和 Linux `bwrap` 沙箱隔离。

- **构造方法**：`Execution(cfg: AgentConfig)`，校验 `cfg` 及 `cfg.env.mode`。
- **属性**：`cfg: AgentConfig`，每次执行都即时读取 `cfg.env.workspace`、`cfg.env.paths` 与 `cfg.env.getEnv()`。
- **核心方法**
  - `buildCommand(argv, workspace, paths) -> list[str]`  
    在 `"host"` 模式原样返回 `argv`；在 `"sandbox"` 模式拼装 `bwrap` 原路径白名单隔离命令（按路径深度排序挂载 `workspace` 与 `paths`，拒绝挂载 `/`、`/proc`、`/dev` 及其子路径）。
  - `execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None, cleanup=False) -> ExecutionResult`
    在当前 `Execution` 上串行启动单个新会话组进程（`start_new_session=True`）：
    - `argv`：非空字符串序列，首项非空，任何参数不含 `\0`，不经 shell 解释；
    - `stdin`：UTF-8 字符串，非阻塞写入后关闭管道；
    - `timeout`：可选有限正数（秒），仅用于版本探测、单次 HTTP、导入导出等有界操作；若期限触发中止且无更优先故障，回收后返回 `Status.TIMEOUT`；
    - `env`：可选单次命令覆盖变量，叠加在 `getEnv()` 副本之上，不回写 `EnvConfig`；
    - `on_stdout` / `on_stderr`：可选实时文本回调；
    - `cleanup`：仅用于取消后的记录导出或资源收尾，启用时必须提供有限正数 `timeout`。启动前已有取消不会阻止收尾，公开取消标记保持置位；启动后的新取消或关闭仍会中断命令。不能用于继续模型会话；
    - **沙箱模式**：找不到 `bwrap` 时返回 `ExecutionResult(Status.FAILED, None, error=...)`，绝不退回 `host`。启用 `--die-with-parent --unshare-user --unshare-pid --unshare-ipc --unshare-uts --cap-drop ALL`，按路径深度挂载 `workspace` 和 `paths`；明确的预启动策略拒绝返回 `Status.REJECTED`。
- **取消、终止与关闭**
  - `terminate(process) -> None`（静态方法）：向指定进程组先发 `SIGTERM` 等待 1 秒，未退出则发 `SIGKILL` 并回收。
  - `cancel() -> None`：置位取消标志；若存在活跃子进程，调用 `terminate` 结束整个进程组。
  - `resetCancellation() -> None`：清除取消标志，由 `Agent` 在新一轮执行前调用。
  - `cancellationRequested() -> bool`：非阻塞查询是否已请求取消。
  - `waitForCancellation(timeout: float | None = None) -> bool`：阻塞等待取消信号或超时。
  - `close() -> None`：幂等关闭，请求取消并等待活动命令、输出回调及管道回收完成，禁止后续 `execute()`；释放失败保留资源供重试。在执行线程的输出回调内同步调用自身 `close()` 立即抛 `RuntimeError`，避免等待自身，关闭应由调用方在回调返回后完成。

### 为什么这样设计

把所有外部命令都收口到 `Execution`：沙箱策略只有一处实现，不会出现“Native 走沙箱、OpenCode 忘了走沙箱”的漏洞；新会话组保证取消或超时能连同孙进程一起清干净；单活跃进程限制让 `cancel()` 目标明确，不会误杀无关进程。

### 用法

```python
from agentrig import Status

exec_res = execution.execute(["python3", "-m", "pytest", "-q"], timeout=30)
if exec_res.status is Status.CANCELLED:
    result.markCancelled()
```

### 使用约定

- 命令以参数列表执行；shell 语法通过显式的 `["/bin/sh", "-c", ...]` 使用。
- `sandbox` 依赖可用的 `bwrap`，后端不可用时返回失败。
- 沙箱按原路径白名单挂载资源。

---

## 5. `ExecutionResult`

**入口**：`from agentrig.exec import ExecutionResult`（定义于 `agentrig/exec/execution.py`）

### 契约

不可变数据类（`@dataclass(frozen=True)`），表示单次操作系统命令的结果快照。

- **字段**
  - `status: Status`：仅 `SUCCEEDED`、`FAILED`、`CANCELLED`、`REJECTED`、`TIMEOUT`。
  - `returncode: int | None`：保留已知真实退出码；正常退出 `0` 且无设施故障是 `SUCCEEDED`，自然非零退出是 `FAILED`。取消或超时导致的退出码也保留，不改写终止原因；未启动或未取得退出码为 `None`。
  - `stdout: str = ""`、`stderr: str = ""`：已取得的输出，失败或中止时可能不完整。
  - `error: str | None = None`：设施故障、准入拒绝或有界超时携带非空诊断；纯粹的自然非零退出只由 `returncode` 解释，`error` 为 `None`。

### 为什么这样设计

退出码记录进程事实，状态记录操作结论；扩展作者不用从负退出码猜测取消、超时或外部终止。

### 用法

```python
from agentrig import Status

res = execution.execute(["opencode", "--version"], timeout=5)
if res.status is Status.SUCCEEDED:
    version = res.stdout.strip()
```

### 职责归属

`ExecutionResult` 记录操作系统命令结果；Harness 依据产品协议裁定会话结论，写入 `AgentResult`。

---

## 6. `CliTool`

**入口**：`from agentrig import CliTool`（定义于 `agentrig/clits/clits.py`，同目录下固定分发 `client.py`、`AGENTRIG_TOOL` 与 `agentrig-cli-tools/SKILL.md`）

### 契约

抽象基类（`ABC`），面向“CLI 工具调用”范式，让调用方无需依赖特定产品的 MCP 或私有 Function Calling 扩展，即可向任意具备命令执行能力的 Harness 暴露带严格 JSON Schema 校验与宿主侧 Python 回调的命令行工具。

- **抽象静态类属性**（由 `__init_subclass__` 在具体子类定义期强制校验）
  - `name: str`：合法标识符 `^[A-Za-z][A-Za-z0-9_-]*$`。
  - `desc: str`：非空字符串，描述工具用途与使用方式。
  - 中间抽象子类不受拦截；具体子类缺失或格式非法时在类定义期直接抛出 `TypeError`。
- **构造方法**
  - `CliTool()`：初始化运行期状态并在构造期立即校验 `self.schema()` 的结构合法性（不支持的 Schema 关键字 fail-closed 直接报错）。
- **必须实现的抽象实例方法**
  - `schema(self) -> Mapping[str, object]`：返回纯标准库核心子集 JSON Schema 字典（保留为实例方法，便于 `"validator"` 回调访问实例上下文）。支持的标准关键字为 `type`、`properties`、`required`、`additionalProperties`、`items`、`enum`、`const`、`minimum`、`maximum`、`minLength`、`maxLength`、`minItems`、`maxItems`、`description`、`title`，以及可选的自定义扩展关键字 `validator`（接收当前字段值并返回 `bool` 的回调：返回 `True` 通过、`False` 失败、返回非 `bool` 按 fail-closed 报错、抛出 `ValueError` 则保留自定义错误说明）。对外输出 Schema 时自动递归剔除 `validator`，仅输出纯净标准 JSON Schema。
- **可选覆写的实例钩子**（均可按需覆写并通过 `super()` 扩展）
  - `hookQuery(self) -> str | Mapping | None`：当模型无参调用 `AGENTRIG_TOOL <name>`（且 stdin 为空）时由本轮服务子线程调用。默认返回 `{"name": self.name, "desc": self.desc, "schema": <剥离 validator 后的纯 JSON Schema>}`；无参查询不计入 `CliToolResult.calls`；若覆写实现抛异常，则记录到 `errors` 并返回非零退出码。
  - `hookReply(self, data: object) -> str | Mapping | None`：仅当模型提交的 JSON 通过 Schema 与全部节点 `validator` 校验后，由本轮服务子线程调用。默认返回 `{"accepted": True}` 表示已收到并记录；覆写后的返回值直接回显给薄客户端作为模型反馈。若 `hookReply` 抛出 `ValueError`，视作业务拒绝并把错误回传模型（非零退出码，不写入 `answers`）；其他未预期异常记为内部错误并返回非零退出码，不击垮服务线程。
- **类方法**
  - `fetch(cls, result: AgentResult) -> CliToolResult`：按 `cls.name` 从 `result.cli_tools` 中强类型取出本工具的运行结果（同时支持 `MyTool.fetch(result)` 与 `tool.fetch(result)`）。
- **按轮 IPC 生命周期方法**（由 `Agent` 在每次 `run` / `stream` / `arun` / `astream` 期间自动调用）
  - `start(socket_path: Path) -> None`：创建本轮记录并启动服务；启动失败回收已建资源并抛异常，未停止前再次启动抛 `RuntimeError`。同一实例的起停由调用方串行管理，不支持跨 Agent 并发共享。
  - `stop(cancel=False) -> CliToolResult`：幂等，默认停止受理并等待在途处理、回调及资源回收，返回本轮同一记录；成功后再次调用直接返回。清理失败为 `FAILED`；重试成功清除已解决的清理错误，可改为 `SUCCEEDED`，若本轮被取消则为 `CANCELLED`。提交拒收记录保留。
  - `stop(cancel=True)`：设置内部取消事件并立即返回当前记录，不等待线程或回调；允许在正常 `stop()` 等待期间调用。服务仍在退出时记录保持 `RUNNING`，退出及清理完成后裁定终态；需要等待完成时再调用默认 `stop()`。取消不强杀已进入的回调。下一次 `start()` 必须等上轮真正退出且资源释放完成，并创建全新记录。

### 为什么这样设计

- **不进入 `AgentConfigBuilder`**：`CliTool` 含有用户子类与 Python 回调，无法静态序列化为 JSON 蓝图；放在 `Agent(builder, cli_tools=...)` 构造期传入，守住了静态蓝图与运行实存的边界。
- **按轮持有服务资源**：包内固定薄客户端与宿主线程通过 Unix socket 通信。工具可顺序复用；一次只服务一个轮次，当前轮未释放前不会被后一次启动接管。沙箱约束客户端进程；`validator` 和钩子在宿主线程以应用权限运行。

### 用法

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, CliTool

class FindingTool(CliTool):
    name = "submit_finding"
    desc = "每定位一个问题就调用本工具提交一条结构化结论。"

    def __init__(self, workspace: Path):
        self.workspace = workspace.resolve(strict=True)
        super().__init__()

    def validateFile(self, value: str) -> bool:
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts:
            return False
        try:
            target = (self.workspace / relative).resolve(strict=True)
            return target.is_relative_to(self.workspace) and target.is_file()
        except (OSError, RuntimeError, ValueError):
            return False

    def schema(self):
        return {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "工作区内存在的相对文件路径",
                    "validator": self.validateFile,
                },
                "reason": {"type": "string", "minLength": 1},
            },
            "required": ["file", "reason"],
            "additionalProperties": False,
        }

    def hookReply(self, data):
        return {"recorded": True, "file": data["file"]}

repo = Path("/srv/repo")
builder = (
    AgentConfigBuilder.default()
    .env.workspace(repo)
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"]})
)
with Agent(builder, cli_tools=FindingTool(repo)) as agent:
    result = agent.run(AgentContext(), "检查仓库并提交发现的问题")
    if FindingTool.name in result.cli_tools:
        tool_res = FindingTool.fetch(result)
        print(tool_res.status.value, tool_res.calls, tool_res.answers, tool_res.errors)
```

路径验证只确认检查时解析出的普通文件位于工作区；后续在宿主回调中打开文件时，仍由调用方控制真实访问及其竞态。

### 使用约定

- 工具实例通过 `Agent(builder, cli_tools=...)` 在运行期挂载；Builder 文件保存静态配置。
- 调用方显式授予命令执行权限；`Factory.canExecuteCommands(builder)` 为 `False` 时构造报错。
- `agentrig-cli-tools` Skill 注入本轮候选上下文，调用方上下文保持原值；同名 Skill 冲突时报错。

---

## 7. `CliToolResult`

**入口**：`from agentrig import CliToolResult`（定义于 `agentrig/clits/clits.py`）

### 契约

普通可变类 `CliToolResult(name)`，记录单轮 CLI 服务。服务线程直接累积原记录，`stop()` 和 `fetch()` 取得同一实例。非阻塞取消返回后在途处理仍可更新记录；等待默认 `stop()` 返回后再编辑。每轮新建，清理重试仍更新原轮记录。

- **字段**
  - `name: str`：工具名（非空字符串）。
  - `status: Status`：从 `PENDING` 开始，服务启动后 `RUNNING`；终态为 `SUCCEEDED`、`CANCELLED`、`FAILED`。零提交也可成功；提交拒绝只进 `errors`；服务或必要清理故障优先于取消。
  - `calls: int = 0`：服务已受理的提交次数。无参查询和客户端本地拒绝不计入。
  - `answers: list[JsonValue]`：被 `hookReply` 接受的原始提交，按序累积，初始为空。
  - `errors: list[str]`：请求、服务和当前未解决的清理诊断，初始为空。重试成功移除已解决的清理诊断，不删除业务提交拒收历史。

### 为什么这样设计

`status` 回答服务怎样收尾，`calls`、`answers` 和 `errors` 回答本轮发生了什么。正常收尾仍可能没有有效提交。服务线程直接更新公开字段，不增加逐项包装方法；起停职责归 `CliTool`。见[设计契约](../../AGENT.md#322-clitool-工具通道与结构化反馈契约)。

### 用法

```python
tool_res = FindingTool.fetch(result)
if tool_res.answers:
    for item in tool_res.answers:
        print(item["file"], item["reason"])
if tool_res.errors:
    print(tool_res.status.value, tool_res.errors)
```

### 使用约定

- `CliToolResult` 是本轮内存记录，业务结果的持久化由调用方决定；对话保存使用 `AgentContext`。
- 每次运行生成新的 `CliToolResult`，调用方可分别保留各轮记录。
