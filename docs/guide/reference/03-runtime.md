# 三、运行时与执行设施

本节涵盖任务执行期间参与调度、结果归口与进程隔离的 5 个类：`Agent`、`AgentResult`、`AgentResultStatus`、`Execution`、`ExecutionResult`。

---

## 1. `Agent`

**入口**：`from agentrig import Agent`（定义于 `agentrig/agent.py`）

### 契约

`Agent` 将一份 `AgentConfigBuilder` 物化为可运行的执行主体，同构持有 `AgentConfig`、`Harness` 和 `Execution`。

- **构造方法**
  - `Agent(builder: AgentConfigBuilder)`  
    只接受 `AgentConfigBuilder`，拒绝直接传入 `AgentConfig`。内部按顺序完成四步：解析匹配的 `HarnessFactory`（仅构造期使用，不长期持有）、调用 `builder.build()` 生成 `cfg`、调用 `factory.createHarness(cfg)` 创建执行后端、创建 `Execution(cfg)`。任意一步失败时，按逆序关闭已创建对象并将自身标记为已关闭。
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
