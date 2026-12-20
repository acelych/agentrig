# 三、运行时、执行设施与 CLI 工具

本节涵盖 `Agent`、`AgentResult`、`AgentEvent`、`Status`、`Execution`、`ExecutionResult`、`CliTool` 与 `CliToolResult`。

> `Status` 和 CLI 工具按轮起停遵循[统一执行状态契约](../../AGENT.md#31a-统一执行状态)。

---

## 1. `Agent`

**入口**：`from agentrig import Agent`（定义于 `agentrig/agent.py`）

### 契约

`Agent` 是面向调用方的轻量调度 Facade，将一份 `AgentConfigBuilder` 物化为可运行的执行主体：先通过 `builder.build()` 取得提供配置与场地服务的 `AgentConfig`，再构造、独占持有并跨轮调度 `Harness`（`_harness`）、`Execution`（`exe`）及可选的 `CliTool`（`_cli_tools`）三套本体同构的活体执行设施。

- **构造方法**
  - `Agent(builder: AgentConfigBuilder)`
    只接受根 Builder。内部调用 `self.cfg = builder.build()`，在同一构建事务中完成四个子构建器（含 CLI 命令执行权限校验、预定 `socket_dir` 路径字节长度核对、客户端环境变量注入与沙箱路径授权综合）并取得冻结的 `AgentConfig`。随后：
    1. 仅当 `cfg.clits.tools` 非空时，在 `cfg.clits.socket_dir`（位于 `HOME_CACHE/clits/` 下）创建独占 `0700` 短目录，并按登记顺序为本 Agent 各创建一个 `CliTool` 实例（单独调用 `builder.build()` 而不构造 `Agent` 时不在磁盘创建该目录；若预定目录在创建前即已存在或创建失败，回滚绝不误删外部已有目录）；
    2. 按已冻结的 `self.cfg` 创建配套 `Harness` 和常驻 `Execution`。
    构造失败按依赖逆序回滚本次取得的活组件、由本实例创建的 Socket 目录及 `self.cfg`。`cfg.builder` 保留调用方原始蓝图快照。
- **公开字段**
  - `cfg: AgentConfig`：当前实例独占的运行配置。
  - `exe: Execution`：当前实例独占的进程执行环境。
- **上下文管理器**
  - `__enter__() -> Agent` / `__exit__(...) -> Literal[False]`
    已关闭或正在关闭时再次进入 `with` 会抛出 `RuntimeError`；退出时保证执行 `close()` 且不吞异常。
- **执行入口**（`prompt` 均接受 `Prompt`、字符串或 `list[str | Path | set[str]]`）
  - `run(context: AgentContext, prompt) -> AgentResult`：调用 `arun` 后用 `join()` 等待。等待被 Ctrl+C 中断时，只取消自己启动且尚未结束的那一轮，等收尾后重抛 `KeyboardInterrupt`。
  - `arun(context: AgentContext, prompt) -> AgentResult`：异步运行（async run）。启动后台工作后直接返回本轮的 `AgentResult`，调用方可以边工作边观察结果。
  - **交付边界**：非阻塞独占 Agent 和 `context.lock`，重叠执行抛出 `RuntimeError`。校验上下文、Prompt 和 ID 后临时提供本轮输入。没有有效主会话输出时移除临时输入；一旦有输出，即使失败或取消也保留本轮输入和可信前缀。发布主终态前释放占用。
- **工作区导出与用量**
  - `copyWorkspace(destination: str | Path) -> Path | None`
    仅当自动创建了临时工作区（`cfg.env.owns_workspace is True` 且 `cfg.env.workspace` 存在）时，将临时工作区复制到 `destination`（保留符号链接）并返回目标 `Path`。运行中或已关闭时调用抛出 `RuntimeError`；目标路径与源工作区重合或互相包含时抛出 `ValueError`；对用户显式提供的工作区发出告警并返回 `None`。
  - `tokenUsage(context: AgentContext, unit: str = "tokens") -> int | None`
    独占上下文，按执行时的技能和投影规则计量，不追加记录。合法历史无法投影或无法准确统计时返回 `None`；非法输入仍报错。运行中或已关闭时调用抛出 `RuntimeError`。
- **取消与关闭**
  - `cancel() -> None`：委托 `exe.cancel()` 置位取消标志并终止活跃进程组。CLI 服务也查询本轮信号，已进入的宿主回调仍由单轮收尾等待。
  - `close() -> None`：运行中调用抛出 `RuntimeError`。先停止并回收全部 CLI 工具服务，再以 `rmdir` 回收本实例创建的独占 Socket 空目录（目录非空等清理错误将保留待回收状态以便重试，且不受运行期动态修改环境变量影响），随后依次关闭 `Harness`、`Execution` 与 `cfg`（由 `AgentConfig` 关闭环境并回收 `owned_paths` 及自有临时工作区）。成功后释放工具实例，重复关闭无副作用。外部业务依赖由下游管理。

### 为什么这样设计

- **配置下沉，Facade 保持纯粹**：繁琐的运行时配置计算、环境变量注入、沙箱白名单合并与专属缓存目录物化已全部收口在 `AgentConfig` 体系内部。`Agent` 同时持有 `_harness`、`exe`、`_cli_tools` 三套单向消费 `self.cfg` 的同构活组件，既避免 `Config ↔ 活执行组件` 循环引用，又使自身只专注于跨轮串行锁、服务起停、结果事件和逆序关闭。
- **只接受 `AgentConfigBuilder` 而不接受 `AgentConfig`**：防止两个 `Agent` 共享同一份带独占目录的 `AgentConfig`，避免一个关闭时删掉另一个正在用的临时目录。
- **调用方持有 `AgentContext`**：对话记录独立于 Agent 存续，调用方可在更换模型或产品后继续使用同一段对话。

### 源码导读：从请求到收尾

以“运行测试并解释失败原因”为例。调用方可以直接等结果，也可以先拿到结果，再决定何时等待。

| 位置 | 这一层做什么 | 交给下一步的内容 |
| --- | --- | --- |
| 调用线程：[`Agent.arun`](../../../agentrig/agent.py) | 占用 Agent 和上下文，校验输入，暂存 Prompt，启动工作线程 | 返回本轮 `AgentResult`；同步 `run` 随即等待它 |
| 工作线程：Agent | 启动 CLI 服务并登记结果 | 调用 `harness(execution, actx, result)` |
| 工作线程：[`Harness.__call__`](../../../agentrig/harness/base.py) | 把原会话转为产品输入，准备本轮的 `emit` | 调用产品 `run(execution, hctx, emit)` |
| 工作线程：产品 `run` | 通过 [`Execution.execute`](../../../agentrig/exec/execution.py) 执行命令，解读各次 `ExecutionResult` | 运行中用 `emit` 报告新内容，结束时返回产品 `Status` |
| 工作线程：Agent | 收尾、释放占用、发布主终态 | 等待中的 `join()` 返回同一份结果 |

`emit` 让基类把新记录写进 `ctx`，并把同一批对象交给读者。**一条命令失败、模型成功解释原因、本轮正常收尾**可以同时成立。产品接入示例见[第 05 章](../05-extending-harness.md)。

### 用法

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer

ctx = AgentContext()
builder = AgentConfigBuilder.default().env.workspace(Path.cwd())
with Agent(builder) as agent:
    result = agent.arun(ctx, [Path("README.md"), "根据项目说明列出示例入口"])
    for event in result.getEventIter():
        if event.session_id is None and isinstance(event.turn, Answer):
            print("回复:", event.turn.content)
    print("状态:", result.status.name, "主会话新增记录:", len(result.getTurns()))
```

### 使用约定

- 上下文由调用方持有和显式保存，`close()` 回收 Agent 自有资源。
- 会话持续到完成、失败或取消；业务时限、重试和上下文裁剪由调用方决定。
- 每个 Agent 串行执行；并发工作使用多个 Agent。

---

## 2. `AgentResult`

**入口**：`from agentrig import AgentEvent, AgentResult`（定义于 `agentrig/utils/result.py`）

### 契约

`AgentResult` 是单次运行的共享记录。`arun` 把这份记录提前交给调用方。即使调用方没有取过一次迭代器，生产者也会把记录写完。

- **构造方法**：`AgentResult()`，初始状态为 `Status.PENDING`。
- **实例属性**
  - `status: Status`：合法子集与转换见[统一执行状态](../../AGENT.md#31a-统一执行状态)。
  - `subagent_ctxs: dict[str, AgentContext]`：按产品会话 ID 直接查找各层已取得的子上下文，包含尚未形成完整委派回执时已核验的记录。
  - `clits: dict[str, CliToolResult]`：只收录本轮已启动工具的结果。它与 `builder.clits` 使用相同的名称，后者保存装配声明。
  - `events: list[AgentEvent]`：按交付顺序追加本轮主、子会话事件。调用方只读。
- **观察方法**
  - `join() -> AgentResult`：阻塞到主终态发布，返回自身。可重复调用或同时等待，不消费记录。中断等待不会取消任务。
  - `getTurns(session_id=None) -> list[TurnContext]`：立即从事件筛选指定会话已交付的记录，默认主会话。每次返回新列表，记录仍是历史中的原对象。没有匹配项时返回空列表。
  - `getClitsIter(clits_name: str) -> Iterator[JsonValue]`：按接受顺序交付提交，服务退出后读完余项即结束。未知名称抛 `KeyError`；已配置但尚未启动时可以等待。
  - `getEventIter() -> Iterator[AgentEvent]`：从第一条开始，读到当前末尾等待。读完主会话的终态事件后自动结束。子会话终态不影响迭代。

### `AgentEvent`

`AgentEvent(status, turn=None, session_id=None)` 的字段只读。`status` 是 `Status`；`turn` 在 `UPDATED` 时必须是原 `TurnContext`，其他状态只能为 `None`；`session_id` 为主会话的 `None` 或子会话的非空产品 ID。第一次交付问题和回答时，读者会依次得到两条 `UPDATED`，分别引用原 `Prompt` 和 `Answer`。

`timestamp: datetime` 在创建事件时自动记录带时区的 UTC 时间，不需要传入。按 `events` 的顺序回放。一次子调用结束后，同一 `session_id` 仍可出现新的 `RUNNING`。

### 为什么这样设计

假设终端正在显示第三条工具记录，你这时才打开审计面板。面板可以从第一条读起，终端照常等第四条。两边各自记住读到哪里，谁也不会取走对方还没看到的内容。关闭面板只丢掉它自己的读取位置，任务仍会继续。

同样，`ctx` 还要留给下一次调用。结果单独固定本轮引用范围，既不用再按 ID 回查，也不会把下一轮的回复误计进来。若调用方编辑了某条共享记录，结果中看到的内容也会改变。

### 用法

```python
from agentrig import Answer, Status

result = agent.run(ctx, "运行单元测试并总结失败原因")
if result.status is Status.SUCCEEDED:
    for answer in (t for t in result.getTurns() if isinstance(t, Answer)):
        print(answer.content)
elif result.status.base() is Status.CANCELLED:
    print(f"已取消，主会话保留了 {len(result.getTurns())} 条记录")
else:
    print("未完成：", result.status.name)
```

### 使用约定

- 控制流依据 `status`。命令、工具及 CLI 提交的诊断分别保留在各自记录中。
- `AgentResult` 用于本次调用的结果交付，跨会话对话通过 `AgentContext.save()` 保存。

---

## 3. `Status`

**入口**：`from agentrig import Status`（定义于 `agentrig/utils/misc.py`）

### 契约

闭合 `IntEnum`，成功为零，其余为非零；值的大小不表示优先级。必须显式比较枚举成员，不能用真假值判断。具体对象的合法子集、转换和优先级见[设计契约](../../AGENT.md#31a-统一执行状态)：

| 成员 | 值 | 含义 |
| --- | --- | --- |
| `SUCCEEDED` | `0` | 达到该操作自己的正常完成条件 |
| `PENDING` | `6` | 刚创建，尚未开始运行 |
| `RUNNING` | `7` | 已开始执行，尚未裁定结果 |
| `UPDATED` | `8` | 仅用于通知上下文更新，不是运行状态 |
| `FAILED` | `100` | 准备、执行、协议核验或必要清理失败 |
| `FAILED_CLEANUP` | `101` | CLI 服务仅清理失败，所属大类为 `FAILED` |
| `FAILED_EARLY_EXIT` | `102` | 工作线程按正常退出码提前退出，未交回会话结果 |
| `FAILED_USAGE` | `103` | 产品确认是参数用法错误 |
| `CANCELLED` | `200` | 外部取消生效，操作未启动或中止 |
| `CANCELLED_INTERRUPT` | `201` | 工作线程收到 `KeyboardInterrupt` 或产品确认因中断退出 |
| `TIMEOUT` | `300` | 有界操作由期限触发中止 |
| `UNSUPPORTED` | `400` | 产品无法无损表达输入或执行所需能力 |
| `UNSUPPORTED_IMAGE` | `401` | 产品或模型明确拒绝图片输入，归入 `UNSUPPORTED` |
| `UNSUPPORTED_PDF` | `402` | 产品或模型明确拒绝 PDF 输入，归入 `UNSUPPORTED` |
| `REJECTED` | `500` | 权限拒绝 |

`base() -> Status` 返回所属大类，没有上级时返回自身。例如 `Status.FAILED_USAGE.base() is Status.FAILED`。`102`、`103` 和 `201` 只用于会话。

工作线程里的 `sys.exit()` 通过结果报告，不会让等待者跟着退出。比如产品用 `argparse` 解析参数，确认因用法错误退出，可返回 `FAILED_USAGE`。单看 `SystemExit(2)` 并不知道原因，按 `FAILED` 处理。外部命令退出码另见 `ExecutionResult.returncode`。

### 为什么这样设计

把 `CANCELLED` 和 `UNSUPPORTED` 从 `FAILED` 里单列出来，上层代码就能直接用枚举分支决定下一步动作（例如遇 `UNSUPPORTED` 时提示更换产品），不必去正则匹配错误文本。

### 用法

```python
from agentrig import Status

match result.status.base():
    case Status.SUCCEEDED:
        ...
    case Status.CANCELLED:
        ...
    case Status.REJECTED:
        ...
    case Status.UNSUPPORTED:
        ...
    case Status.TIMEOUT:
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
    在当前 `Execution` 上启动一个独立进程会话（`start_new_session=True`）。同一实例已有活动命令时，重叠调用抛 `RuntimeError`，不会排队：
    - `argv`：非空字符串序列，首项非空，任何参数不含 `\0`，不经 shell 解释；
    - `stdin`：UTF-8 字符串，非阻塞写入后关闭管道；
    - `timeout`：可选有限正数（秒），仅用于版本探测、单次 HTTP、导入导出等有界操作；若期限触发中止且无更优先故障，回收后返回 `Status.TIMEOUT`；
    - `env`：可选单次命令覆盖变量，叠加在 `getEnv()` 副本之上，不回写 `EnvConfig`；
    - `on_stdout` / `on_stderr`：按行接收对应输出流的文本，流结束时也交付末尾没有换行符的部分。这里收到的是进程输出，是否构成一条会话记录由产品协议决定；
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

运行期间的命令共用 `Execution`，因此使用同一份工作区、环境变量和沙箱策略。`execute` 内部的局部函数 `run()` 准备命令并启动子进程，`collect()` 处理管道、监测取消和超时、回收进程并汇总结果。取消针对活动进程组。应用直接调用 `agent.exe.execute(...)` 也走这条路径，不经过模型或会话记录逻辑。

### 用法

```python
from agentrig import Status

exec_res = execution.execute(["python3", "-m", "pytest", "-q"], timeout=30)
if exec_res.status is Status.CANCELLED:
    print("测试被取消，已收到的输出：", exec_res.stdout)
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

`ExecutionResult` 记录操作系统命令结果；Harness 依据产品协议返回 `Status`，Agent 完成收尾再发布主终态。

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
  - `CliTool(cfg: AgentConfig, *args, **kwargs)`：由 Agent 调用具体子类。基类先设置 `self.cfg`（与 `agent.cfg` 是同一对象）并初始化服务字段，再调用 `self.hookInit(*args, **kwargs)`，最后校验 `self.schema()`。钩子参数不匹配、初始化异常或 Schema 非法均使构造失败。
- **必须实现的抽象实例方法**
  - `schema(self) -> Mapping[str, object]`：返回纯标准库核心子集 JSON Schema 字典（保留为实例方法，便于 `"validator"` 回调访问实例上下文）。支持的标准关键字为 `type`、`properties`、`required`、`additionalProperties`、`items`、`enum`、`const`、`minimum`、`maximum`、`minLength`、`maxLength`、`minItems`、`maxItems`、`description`、`title`，以及可选的自定义扩展关键字 `validator`（接收当前字段值并返回 `bool` 的回调：返回 `True` 通过、`False` 失败、返回非 `bool` 按 fail-closed 报错、抛出 `ValueError` 则保留自定义错误说明）。对外输出 Schema 时自动递归剔除 `validator`，仅输出纯净标准 JSON Schema。
- **可选覆写的实例钩子**
  - `hookInit(self, ...) -> None`：默认无需参数。子类按业务需要定义参数，对应 `builder.clits.add(tool_type, *args, **kwargs)` 传入的位置与关键字参数。通过此钩子初始化业务字段，无需覆写构造函数。每个实例只调用一次，业务状态可以跨轮保留。
  - `hookQuery(self) -> str | Mapping | None`：当模型无参调用 `AGENTRIG_TOOL <name>`（且 stdin 为空）时由本轮服务子线程调用。默认返回 `{"name": self.name, "desc": self.desc, "schema": <剥离 validator 后的纯 JSON Schema>}`；无参查询不计入 `CliToolResult.calls`；若覆写实现抛异常，则记录到 `errors` 并返回非零退出码。
  - `hookReply(self, data: object) -> str | Mapping | None`：仅当模型提交的 JSON 通过 Schema 与全部节点 `validator` 校验后，由本轮服务子线程调用。默认返回 `{"accepted": True}` 表示已收到并记录；覆写后的返回值直接回显给薄客户端作为模型反馈。若 `hookReply` 抛出 `ValueError`，视作业务拒绝并把错误回传模型（非零退出码，不写入 `answers`）；其他未预期异常记为内部错误并返回非零退出码，不击垮服务线程。
- **类方法**
  - `fetch(cls, result: AgentResult) -> CliToolResult`：按 `cls.name` 从 `result.clits` 取出本轮记录，支持 `MyTool.fetch(result)` 与 `tool.fetch(result)`。
- **按轮 IPC 生命周期方法**（由 `Agent` 在每次 `run` / `arun` 期间自动调用）
  - `start(socket_path: Path) -> CliToolResult`：创建本轮记录、启动服务并立即返回记录。启动失败回收已建资源并抛异常，未停止前再次启动抛 `RuntimeError`。服务由 Agent 管理，单轮 `stop()` 后工具实例仍可继续使用。
  - `stop(cancel=False) -> CliToolResult`：幂等，默认停止受理并等待在途处理、回调及资源回收，返回本轮同一记录。仅清理失败时为 `FAILED_CLEANUP`，重试成功清除已解决的清理错误，恢复 `SUCCEEDED` 或 `CANCELLED`。若服务本身发生故障，重复停止或关闭后仍为 `FAILED`。服务故障与提交拒收的诊断保留。
  - `stop(cancel=True)`：设置内部取消事件并立即返回当前记录，不等待线程或回调；允许在正常 `stop()` 等待期间调用。服务仍在退出时记录保持 `RUNNING`，退出及清理完成后裁定终态；需要等待完成时再调用默认 `stop()`。取消不强杀已进入的回调。下一次 `start()` 必须等上轮真正退出且资源释放完成，并创建全新记录。

### 为什么这样设计

- **声明与实例分开**：`builder.clits` 只保存类型和业务参数。Agent 在实际工作区确定后构造工具，子类可通过 `self.cfg.env.workspace` 使用该目录。多个 Agent 可复用同一份声明，独立持有各自的工具实例。
- **按轮持有服务资源**：包内固定薄客户端与宿主线程通过 Unix socket 通信。工具可顺序复用；一次只服务一个轮次，当前轮未释放前不会被后一次启动接管。沙箱约束客户端进程；`validator` 和钩子在宿主线程以应用权限运行。

### 用法

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, CliTool

class FindingTool(CliTool):
    name = "submit_finding"
    desc = "每定位一个问题就调用本工具提交一条结构化结论。"

    def validateFile(self, value: str) -> bool:
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts:
            return False
        try:
            workspace = self.cfg.env.workspace.resolve(strict=True)
            target = (workspace / relative).resolve(strict=True)
            return target.is_relative_to(workspace) and target.is_file()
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
    .clits.add(FindingTool)
)
with Agent(builder) as agent:
    result = agent.run(AgentContext(), "检查仓库并提交发现的问题")
    if FindingTool.name in result.clits:
        tool_res = FindingTool.fetch(result)
        print(tool_res.status.value, tool_res.calls, tool_res.answers, tool_res.errors)
```

路径验证只确认检查时解析出的普通文件位于工作区；后续在宿主回调中打开文件时，仍由调用方控制真实访问及其竞态。

### 使用约定

- 工具类型通过 `builder.clits.add()` 登记。没有业务参数时可以省略 `hookInit`。文件读写不处理工具声明。
- 调用方显式授予命令执行权限；`Factory.canExecuteCommands(builder)` 为 `False` 时构造报错。
- 执行与计量共用临时技能 `agentrig-cli-tools`。同名冲突时拒绝覆盖；本次登记的技能在释放上下文前移除，失败和取消也遵守此约定。

---

## 7. `CliToolResult`

**入口**：`from agentrig import CliToolResult`（定义于 `agentrig/clits/clits.py`）

### 契约

普通可变类 `CliToolResult(name)`，记录单轮 CLI 服务。服务线程直接累积原记录，`stop()` 和 `fetch()` 取得同一实例。非阻塞取消返回后在途处理仍可更新记录；等待默认 `stop()` 返回后再编辑。每轮新建，清理重试仍更新原轮记录。

- **字段**
  - `name: str`：工具名（非空字符串）。
  - `status: Status`：从 `PENDING` 开始，服务启动后 `RUNNING`；终态为 `SUCCEEDED`、`CANCELLED`、`FAILED` 或 `FAILED_CLEANUP`。用 `status.base() is Status.FAILED` 统一判断失败。零提交也可成功；提交拒绝只进 `errors`；服务或必要清理故障优先于取消。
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
