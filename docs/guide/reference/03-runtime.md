# 三、运行时、执行设施与 CLI 工具

本节涵盖任务执行期间参与调度、结果归口、进程隔离与 CLI 工具通道的 7 个类：`Agent`、`AgentResult`、`AgentResultStatus`、`Execution`、`ExecutionResult`、`CliTool`、`CliToolResult`。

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
  - `cancel() -> None`：线程安全地委托 `exe.cancel()` 置位取消标志并终止活跃进程组（存在活跃子进程时同步等待进程组回收）。
  - `close() -> None`：运行中调用抛出 `RuntimeError`。按 `Harness`、`Execution`、`AgentConfig` 顺序释放资源；如果某步释放失败，未释放部分允许再次调用 `close()` 重试；全部完成后再次调用幂等。

### 为什么这样设计

- **只接受 `AgentConfigBuilder` 而不接受 `AgentConfig`**：防止两个 `Agent` 共享同一份带独占目录的 `AgentConfig`，避免一个关闭时删掉另一个正在用的临时目录。
- **不拥有 `AgentContext`**：把对话记录留在调用方手里，才能做到关闭旧 `Agent`、换新模型或换新产品后直接继续同一段对话。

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

### 明确不做什么

- 不保存 `AgentContext` 引用，也不在 `close()` 时自动保存或清空对话。
- 不设全局总运行超时，不自动重试，不自动裁剪上下文。
- 不支持单实例并发执行；需要并发时应创建多个 `Agent`。

---

## 2. `AgentResult`

**入口**：`from agentrig import AgentResult`（定义于 `agentrig/utils/result.py`）

### 契约

`AgentResult` 是单次运行的共享可变结果记录，由 `Agent` 创建并交给 `Harness` 更新，最后返回给调用方。

- **构造方法**：`AgentResult()`，初始状态为 `AgentResultStatus.PENDING`。
- **实例属性**
  - `status: AgentResultStatus`：当前状态。
  - `text: str`：本轮累积的答复文本，初始为空字符串。
  - `error: str | None`：失败或不支持时的错误说明；成功、取消或运行中时为 `None`。
  - `artifacts: dict[str, Path]`：显式登记的产物路径表。
  - `cli_tools: dict[str, CliToolResult]`：本次运行各 `CliTool` 的调用与提交结果表（推荐通过 `MyTool.fetch(result)` 强类型取出）。
  - `context_id: str`：关联的 `AgentContext.id`。
  - `added_turn_ids: tuple[str, ...]`：本次向 `context.turns` 追加的全部轮次 ID，按顺序排列且互不重复。
  - `started: bool`：是否已进入过 `RUNNING`，调用 `markRunning()` 后变为 `True`。
- **只读属性**
  - `complete -> bool`：等价于 `self.status is AgentResultStatus.SUCCEEDED`。
  - `turns -> int`：等价于 `len(self.added_turn_ids)`。
- **更新方法**（均返回 `self`）
  - `markRunning()`：设为 `RUNNING`、清空 `error`、置 `started = True`。
  - `appendText(text: str)`：校验 `str` 后追加到 `text`。
  - `addArtifact(name: str, path: str | Path)`：登记非空名称对应的 `Path`。
  - `setCliTools(results: Mapping[str, CliToolResult])`：校验键名与 `CliToolResult.name` 一致后写入 `cli_tools`。
  - `markSucceeded()`：设为 `SUCCEEDED`、清空 `error`。
  - `markFailed(error: str)`：要求非空错误说明，设为 `FAILED`。
  - `markCancelled()`：设为 `CANCELLED`、清空 `error`。
  - `markUnsupported(error: str)`：要求非空错误说明，设为 `UNSUPPORTED`。
  - `setContextTurns(context_id: str, turn_ids: tuple[str, ...] | list[str])`：校验非空且无重复后写入关联上下文与新增轮次 ID。

### 为什么这样设计

整个调用链共用同一个 `AgentResult` 实例，这样即便运行中途被取消或出错，之前已经写入的 `text`、`artifacts`、`context_id` 和 `added_turn_ids` 仍然完整保留。`started` 字段则用于区分“前置校验/投影阶段即失败（尚未进入 `RUNNING`）”与“已经启动执行后失败或取消”；至于本轮 `Prompt` 是否写入 `context.turns`，则以是否收到至少一条有效输出 `TurnContext` 为准（可通过 `added_turn_ids` 准确判断）。

### 用法

```python
from agentrig import AgentResultStatus

result = agent.run(ctx, "运行单元测试并总结失败原因")
if result.complete:
    print(result.text)
elif result.status is AgentResultStatus.CANCELLED:
    print(f"已取消，保留了 {result.turns} 条已提交轮次")
else:
    print(f"未完成 ({result.status.value}): {result.error}")
```

### 明确不做什么

- 不再额外增加 `error_kind` 子枚举。
- 不内置 `toJson()`；跨会话保存的对象是 `AgentContext`，而不是单次结果回执。

---

## 3. `AgentResultStatus`

**入口**：`from agentrig import AgentResultStatus`（定义于 `agentrig/utils/result.py`）

### 契约

闭合六态字符串枚举（`str, Enum`）：

| 成员 | 值 | 含义 |
| --- | --- | --- |
| `PENDING` | `"pending"` | 刚创建，尚未开始运行 |
| `RUNNING` | `"running"` | 已通过前置投影并开始执行 |
| `SUCCEEDED` | `"succeeded"` | 会话按产品协议到达有效完成态，不等同于进程退出码为 0 |
| `FAILED` | `"failed"` | 执行期间出现网络、协议、工具或内部错误，必带非空 `error` |
| `CANCELLED` | `"cancelled"` | 响应外部取消请求或流早停而终止 |
| `UNSUPPORTED` | `"unsupported"` | 当前产品无法表达这份上下文或能力需求，必带非空 `error` |

### 为什么这样设计

把 `CANCELLED` 和 `UNSUPPORTED` 从 `FAILED` 里单列出来，上层代码就能直接用枚举分支决定下一步动作（例如遇 `UNSUPPORTED` 时提示更换产品），不必去正则匹配错误文本。

### 用法

```python
from agentrig import AgentResultStatus

match result.status:
    case AgentResultStatus.SUCCEEDED:
        ...
    case AgentResultStatus.CANCELLED:
        ...
    case AgentResultStatus.UNSUPPORTED:
        ...
    case AgentResultStatus.FAILED:
        ...
```

### 明确不做什么

- 不接受运行期扩展新成员，不混入业务流程状态（如待审批、验收失败）。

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
  - `execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None) -> ExecutionResult`  
    在当前 `Execution` 上串行启动单个新会话组进程（`start_new_session=True`）：
    - `argv`：非空字符串序列，首项非空，任何参数不含 `\0`，不经 shell 解释；
    - `stdin`：UTF-8 字符串，非阻塞写入后关闭管道；
    - `timeout`：可选有限正数（秒），仅用于版本探测、单次 HTTP、导入导出等有界操作；超时后终止整组进程并返回 `status="timed_out"`；
    - `env`：可选单次命令覆盖变量，叠加在 `getEnv()` 副本之上，不回写 `EnvConfig`；
    - `on_stdout` / `on_stderr`：可选实时文本回调；
    - **沙箱模式**：查找 `bwrap`，找不到时直接返回 `ExecutionResult("failed", None, error=...)`，绝不退回 `host`。启用 `--die-with-parent --unshare-user --unshare-pid --unshare-ipc --unshare-uts --cap-drop ALL`，按路径深度顺序挂载 `workspace`（`--bind`）和 `paths`（`--bind` 或 `--ro-bind`），拒绝挂载 `/`、`/proc`、`/dev` 及其下级路径，最后加上 `--proc /proc --dev /dev --chdir <workspace> -- <argv>`。
- **取消、终止与关闭**
  - `terminate(process) -> None`（静态方法）：向指定进程组先发 `SIGTERM` 等待 1 秒，未退出则发 `SIGKILL` 并回收。
  - `cancel() -> None`：置位取消标志；若存在活跃子进程，调用 `terminate` 结束整个进程组。
  - `resetCancellation() -> None`：清除取消标志，由 `Agent` 在新一轮执行前调用。
  - `cancellationRequested() -> bool`：非阻塞查询是否已请求取消。
  - `waitForCancellation(timeout: float | None = None) -> bool`：阻塞等待取消信号或超时。
  - `close() -> None`：幂等关闭，触发 `cancel()` 并禁止后续 `execute()`。

### 为什么这样设计

把所有外部命令都收口到 `Execution`：沙箱策略只有一处实现，不会出现“Native 走沙箱、OpenCode 忘了走沙箱”的漏洞；新会话组保证取消或超时能连同孙进程一起清干净；单活跃进程限制让 `cancel()` 目标明确，不会误杀无关进程。

### 用法

```python
exec_res = execution.execute(["python3", "-m", "pytest", "-q"], timeout=30)
if exec_res.status == "cancelled":
    result.markCancelled()
```

### 明确不做什么

- 不支持 `shell=True`；需要 shell 语法时必须显式传入 `["/bin/sh", "-c", ...]`。
- 不在 `bwrap` 不可用时悄悄降级为 `"host"` 模式。
- 不做虚拟路径重映射。

---

## 5. `ExecutionResult`

**入口**：`from agentrig.exec import ExecutionResult`（定义于 `agentrig/exec/execution.py`）

### 契约

不可变数据类（`@dataclass(frozen=True)`），表示单次操作系统命令的结果快照。

- **字段**
  - `status: str`：限定为 `"exited"`、`"timed_out"`、`"cancelled"`、`"failed"` 四者之一。
  - `returncode: int | None`：进程退出码；当 `status == "exited"` 时必须为 `int`（拒绝 `None` 和 `bool`）。
  - `stdout: str = ""`：完整标准输出。
  - `stderr: str = ""`：完整标准错误。
  - `error: str | None = None`：未能启动或执行故障时的错误描述。

### 为什么这样设计

把退出码和四态 `status` 分开后，调用方不需要靠猜测负退出码来分辨“进程超时了”“被用户取消了”还是“被外部信号杀掉了”。

### 用法

```python
res = execution.execute(["opencode", "--version"], timeout=5)
if res.status == "exited" and res.returncode == 0:
    version = res.stdout.strip()
```

### 明确不做什么

- 不代表 `AgentResult`；进程 `returncode == 0` 只是操作系统层面的事实，不直接等于会话成功。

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
  - `start(socket_path: Path) -> None`：在指定 Unix Domain Socket 路径绑定套接字并拉起本轮守护子线程；未停止前拒绝重复启动。计数、`answers` 与 `errors` 均归子线程局部状态维护。
  - `stop() -> CliToolResult`：关闭套接字、删除 `.sock` 文件、等待子线程退出并直接返回本轮冻结的 `CliToolResult`。

### 为什么这样设计

- **不进入 `AgentConfigBuilder`**：`CliTool` 含有用户子类与 Python 回调，无法静态序列化为 JSON 蓝图；放在 `Agent(builder, cli_tools=...)` 构造期传入，守住了静态蓝图与运行实存的边界。
- **固定 `agentrig/clits/` 目录 + Unix Domain Socket + 按轮子线程**：包内固定分发 `clits.py`、`client.py`、`AGENTRIG_TOOL` 与 `agentrig-cli-tools/SKILL.md`，零代码生成且只读挂载一次即可同时覆盖客户端与 Skill 文档；Unix Domain Socket 穿透 `bwrap --unshare-ipc` 与 `--unshare-pid`；按轮 `start` / `stop` 让每轮统计天然隔离且空闲期零后台线程。

### 用法

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, CliTool

class FindingTool(CliTool):
    name = "submit_finding"
    desc = "每定位一个问题就调用本工具提交一条结构化结论。"

    def __init__(self, workspace: Path):
        self.workspace = workspace
        super().__init__()

    def schema(self):
        return {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "工作区内存在的相对文件路径",
                    "validator": lambda p: (self.workspace / p).is_file(),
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
    tool_res = FindingTool.fetch(result)
    print(tool_res.calls, tool_res.answers, tool_res.errors)
```

### 明确不做什么

- 不进入 `AgentConfigBuilder.save()` / `load()` 静态蓝图文件。
- 不在 `Agent` 构造期偷偷替调用方打开命令执行权限；若 `Factory.canExecuteCommands(builder)` 为 `False`，直接报错拒绝。
- 不原地修改调用方持有的 `AgentContext.persist.system.skills`（`agentrig-cli-tools` Skill 注入仅作用于单次运行的候选副本；若调用方已注册同名 skill 则直接报错）。

---

## 7. `CliToolResult`

**入口**：`from agentrig import CliToolResult`（定义于 `agentrig/clits/clits.py`）

### 契约

不可变数据类（`@dataclass(frozen=True)`），记录单次 `Agent` 运行中某一个 `CliTool` 的全部调用与提交事实。

- **字段**（4 个正交字段，无冗余派生属性，不提供 `toJson()`）
  - `name: str`：工具名（非空字符串）。
  - `calls: int = 0`：本轮模型发起提交（含通过与未通过校验）的总次数（非负严格整数；`calls > 0` 即表示模型尝试提交过；无参 `hookQuery()` 不计入）。
  - `answers: tuple[JsonValue, ...] = ()`：本轮通过 Schema、`validator` 回调并经 `hookReply` 接受的全部 JSON 答案，按提交顺序排列（支持单轮记录多个 JSON）。
  - `errors: tuple[str, ...] = ()`：本轮每次校验失败、`hookReply` 拒绝或钩子异常的错误记录，按发生顺序排列。

### 为什么这样设计

只保留四个彼此正交的原始事实字段，即可直接回答“是否调用、调用几次、是否给出有效答案、交了哪些 JSON、每次失败原因是什么”，避免重复派生属性和不必要的序列化包袱（与 `AgentResult` 保持同一克制原则）。

### 用法

```python
tool_res = FindingTool.fetch(result)
if tool_res.answers:
    for item in tool_res.answers:
        print(item["file"], item["reason"])
elif tool_res.errors:
    print("提交未通过:", tool_res.errors[-1])
```

### 明确不做什么

- 不提供 `toJson()`；跨会话保存的对象是 `AgentContext`，而非单轮工具调用回执。
- 不跨 `Agent.run()` 累计；每次运行都会生成全新的 `CliToolResult`。
