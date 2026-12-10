# 四、上下文与轮次模型

本节涵盖对话历史与工具记录相关的全部 20 个类，均定义于 `agentrig/utils/context.py` 并从根包 `agentrig` 导出：

- **上下文容器**：`AgentContext`、`PersistContext`、`SystemContext`、`ProjectContext`
- **轮次基类与核心内容**：`TurnContext`、`Prompt`、`Reasoning`、`ReasoningState`、`Answer`
- **工具调用基类与状态**：`ToolCall`、公共 [`Status`](03-runtime.md#3-status)
- **标准工具调用与自定义兜底**：`ReadToolCall`、`WriteToolCall`、`EditToolCall`、`GrepToolCall`、`GlobToolCall`、`WebFetchToolCall`、`SubagentToolCall`、`BashToolCall`、`CustomToolCall`

整套模型让对话和工具轨迹归调用方所有，并且独立于具体执行产品，既可以直接存盘回放，也可以在产品间转移。

---

## 一、上下文容器

### 1. `AgentContext`

**入口**：`from agentrig import AgentContext`

#### 契约

- **构造方法**：`AgentContext(*, persist: PersistContext | None = None, turns: list[TurnContext] | None = None)`
  自动生成带毫秒时间戳前缀的唯一 `id`（格式 `"{unix_ms}-{uuid4_hex_6}"`），初始化 `revision = 0`、`persist`（默认空 `PersistContext()`）、`turns` 列表以及公开实例锁 `lock = Lock()`。
- **属性**：`id: str`、`revision: int`、`persist: PersistContext`、`turns: list[TurnContext]`、`lock: threading.Lock`。
- **分叉与拷贝**
  - `fork() -> AgentContext`：非阻塞获取 `self.lock`（已被占用时抛出 `RuntimeError`），校验 `self.validate()` 后深拷贝 `persist` 与 `turns`，返回带有全新 `id`、`revision = 0` 和独立 `lock` 的新 `AgentContext`，释放 `self.lock`。
  - `__copy__() -> AgentContext` / `__deepcopy__(memo) -> AgentContext`：直接委托 `fork()`，确保 `copy.copy(ctx)` 与 `copy.deepcopy(ctx)` 同样产出全新 `id`、`revision = 0` 与独立 `lock` 的安全副本（不会产生同 `id` 影子对象）。
- **校验与 JSON 转换**
  - `validate() -> None`：检查 `id` 非空、`revision` 为非负整数（拒绝 `bool`）、`persist` 合法、`turns` 中每项均为合法 `TurnContext` 且 `turn.id` 互不重复。
  - `toJson() -> dict[str, JsonValue]`：先校验，再导出含 `id`、`revision`、`persist`、`turns` 的字典。
  - `fromJson(value: Mapping) -> AgentContext`（类方法）：严格校验字段集合与每个轮次对象后还原。
- **文件持久化**
  - `defaultDirectory() -> Path`（类方法）：返回当前 `EnvConfigBuilder.HOME_CONTEXTS`。
  - `save(directory: str | Path | None = None) -> None`：校验上下文，核对目标文件现有 `revision` 防止旧副本覆盖新版本，递增 `revision`，以目录 `0700`、文件 `0600`、`fsync` + `os.replace` 原子写入 `{id}.json`（拒绝符号链接目标）。
  - `load(id: str, directory: str | Path | None = None) -> AgentContext`（类方法）：拒绝包含 `/`、`\`、`..` 的非法 ID，读取 `{id}.json` 并经 `fromJson()` 还原。
  - `listContexts(directory: str | Path | None = None) -> list[str]`（类方法）：扫描目标目录下的 `*.json` 并按文件名排序返回可读上下文 ID 列表；目录不存在时返回空列表。

#### 为什么这样设计

把 `AgentContext` 做成脱离 `Agent` 存活的独立记录，同时自带公开实例锁 `lock` 与显式 `fork()`，带来四个直接好处：不启动 `Agent` 就能读写会话列表；带时间戳前缀的 ID 让文件名顺序就是时间顺序；乐观 `revision` 校验防止多处打开同一份会话时彼此静默覆盖；公开 `lock` 既能让 `Agent` 在运行时拦截同一上下文的并发冲突，又能供调用方在外部读写时共用，而 `fork()` 则安全解决多 Agent 从同一历史分叉并行的需求。

#### 用法

```python
from agentrig import AgentContext, PersistContext, SystemContext

ctx = AgentContext(persist=PersistContext(system=SystemContext(meta="仅使用标准库。")))
branch = ctx.fork()  # 新 id、revision=0、独立 lock，与 ctx 互不影响
ctx.save()
restored = AgentContext.load(ctx.id)
```

#### 明确不做什么

- 不提供 `setRevision()`。
- 不自动截断或压缩 `turns` 列表；上下文裁剪策略交由上层业务决定。

---

### 2. `PersistContext`

**入口**：`from agentrig import PersistContext`

#### 契约

- **构造方法**：`PersistContext(system: SystemContext | None = None, project: ProjectContext | None = None)`。
- **属性**：`system: SystemContext`、`project: ProjectContext`。
- **方法**：`validate()`、`toJson()`、`fromJson(value)`（类方法）。

#### 为什么这样设计

将跨轮次持续生效的背景约定和按时间累积的 `turns` 分开，各产品在投影时可以直接把持久背景放进系统消息，而不用把它伪装成一条假的用户输入。

#### 用法

```python
from pathlib import Path
from agentrig import PersistContext, ProjectContext, SystemContext

persist = PersistContext(
    system=SystemContext(meta="严格遵守编码规范。"),
    project=ProjectContext(texts=["运行环境为 Python 3.12。"], files=[Path("AGENTS.md")]),
)
```

#### 明确不做什么

- 不放单轮临时指令或单轮附件，那些属于 `Prompt`。

---

### 3. `SystemContext`

**入口**：`from agentrig import SystemContext`

#### 契约

- **构造方法**：`SystemContext(meta: str = "", tools: str = "", skills: Mapping[str, tuple[str, str | Path]] | None = None)`。
- **属性**
  - `meta: str`：总体角色与行为约束。
  - `tools: str`：补充工具使用说明。
  - `skills: dict[str, tuple[str, Path]]`：已登记的技能目录，映射 `技能名 -> (简短说明, 技能文件路径)`。
- **方法**
  - `validate()`、`toJson()`、`fromJson(value)`（类方法）。
  - `path(value: str | Path) -> Path`（静态方法）：共用的路径类型校验与 `Path` 转换辅助方法。
  - `validateKeys(value: Mapping, keys: Iterable[str]) -> None`（静态方法）：共用的严格 JSON 字段集合校验辅助方法。

#### 为什么这样设计

`skills` 只登记技能名称、说明和路径，不在构造期把所有技能正文一次性塞进 `meta`。这样可以按需激活指定技能，避免无关文档占满上下文窗口。

#### 用法

```python
from pathlib import Path
from agentrig import SystemContext

system = SystemContext(
    meta="先看设计文档再改代码。",
    skills={"release-check": ("发版前核对清单", Path("skills/release-check/SKILL.md"))},
)
```

#### 明确不做什么

- 不在构造或 `validate()` 时去读磁盘文件，文件读取统一推迟到执行前投影阶段。

---

### 4. `ProjectContext`

**入口**：`from agentrig import ProjectContext`

#### 契约

- **构造方法**：`ProjectContext(texts: list[str] | None = None, files: list[str | Path] | None = None)`
  `texts` 与 `files` 默认均为空列表 `[]`，不替调用方隐式添加 `AGENTS.md` 或 `CLAUDE.md`。
- **属性**：`texts: list[str]`、`files: list[Path]`。
- **方法**：`validate()`、`toJson()`、`fromJson(value)`（类方法）。

#### 为什么这样设计

保持所见即所得：调用方显式列出的每一个文件都是必需材料，缺失即在投影阶段明确报错；不靠文件名猜测是否可选，也不会把未声明的仓库文档偷偷塞进提示词。

#### 用法

```python
from pathlib import Path
from agentrig import ProjectContext

project = ProjectContext(files=[Path("docs/AGENT.md")])
```

#### 明确不做什么

- 不隐式添加任何默认文件；列表中的文件缺失、非普通文件或不可读 UTF-8 时统一在投影阶段报错。

---

## 二、轮次基类与核心内容

### 5. `TurnContext`

**入口**：`from agentrig import TurnContext`

#### 契约

抽象基类（`ABC`），既是历史记录元素，也是 `stream()` / `astream()` 直接产出的流式对象。

- **构造方法**：`TurnContext(id: str | None = None)`，省略时自动生成唯一非空 ID。
- **属性**：`id: str`。
- **方法**
  - `validate() -> None`（抽象）：校验字段合法性。
  - `toJson() -> dict[str, JsonValue]`（抽象）：导出含 `"type"` 判别标签的规范字典。
  - `fromJson(value: Mapping) -> TurnContext`（类方法）：按 `"type"` 分发到具体子类还原，并执行严格规范往返核对，拒绝多余或非规范字段。

#### 为什么这样设计

用同一套 `TurnContext` 承担流式推送与历史记录，省去了平行的 `StreamEvent` 类以及两者之间的重复转换逻辑。

#### 用法

```python
from agentrig import Answer, Prompt, Reasoning, ToolCall, TurnContext

def renderTurn(turn: TurnContext) -> None:
    if isinstance(turn, Prompt):
        print(f"[用户] {turn.content}")
    elif isinstance(turn, Reasoning):
        print(f"[思考:{turn.state.value}] {turn.content or ''}")
    elif isinstance(turn, ToolCall):
        print(f"[工具:{type(turn).__name__}] status={turn.status.value}")
    elif isinstance(turn, Answer):
        print(f"[回复] {turn.content}")
```

#### 明确不做什么

- 不表示半截 token 碎片；每个 `TurnContext` 都是经过校验的完整语义记录。

---

### 6. `Prompt`

**入口**：`from agentrig import Prompt`（继承 `TurnContext`，JSON `"type"` 为 `"prompt"`）

#### 契约

- **构造方法**：`Prompt(content: str, files: Sequence[str | Path] | None = None, skills: list[str] | None = None, *, id: str | None = None)`。
- **属性**：`content: str`、`files: list[Path]`、`skills: list[str]`。
- **方法**
  - `fromInput(value: Prompt | str | tuple) -> Prompt`（静态方法）：将字符串、`(content, files)`、`(content, files, skills)` 或 `Prompt` 实例统一规范化为校验通过的 `Prompt`。
  - `validate()`、`toJson()`、`fromJson(value)`。

#### 为什么这样设计

既保留了 `agent.run(ctx, "一句话指令")` 的简洁写法，又允许复杂调用传入附件路径和本轮技能，而底层产品始终只需要面对强类型的 `Prompt`。

#### 用法

```python
from pathlib import Path
from agentrig import Prompt

p = Prompt("核对接口变更", files=[Path("docs/AGENT.md")], skills=["api-review"])
```

#### 明确不做什么

- 不在对象里直接存储文件字节内容，仅记录路径。

---

### 7. `Reasoning` 与 8. `ReasoningState`

**入口**：`from agentrig import Reasoning, ReasoningState`（`Reasoning` 继承 `TurnContext`，JSON `"type"` 为 `"reasoning"`）

#### 契约

- **`ReasoningState(str, Enum)`**：`FULL = "full"`（完整思考正文）、`SUMMARY = "summary"`（摘要）、`UNAVAILABLE = "unavailable"`（存在思考步骤但未提供明文）。
- **`Reasoning(state: ReasoningState | str, content: str | None = None, *, id: str | None = None)`**
  - 属性：`state: ReasoningState`、`content: str | None`。
  - 校验规则：`state` 必须为有效 `ReasoningState`，`content` 必须为 `str` 或 `None`（部分产品如 `Native` 与 `OpenCode` 在投影时进一步要求 `FULL` 且 `content` 非 `None`）。
  - 方法：`validate()`、`toJson()`、`fromJson(value)`。

#### 为什么这样设计

不同模型对思考过程的暴露程度不同：有的给全文，有的给摘要，有的只告知发生过推理但不给原文。用 `ReasoningState` 明确区分这三种情况，不会把“拿不到原文”误记成空字符串。

#### 用法

```python
from agentrig import Reasoning, ReasoningState

r1 = Reasoning(ReasoningState.FULL, "先检查校验逻辑，再定位问题。")
r2 = Reasoning(ReasoningState.UNAVAILABLE)
```

#### 明确不做什么

- 不混入面向用户的最终答复，最终答复一律用 `Answer`。

---

### 9. `Answer`

**入口**：`from agentrig import Answer`（继承 `TurnContext`，JSON `"type"` 为 `"answer"`）

#### 契约

- **构造方法**：`Answer(content: str, *, id: str | None = None)`。
- **属性**：`content: str`。
- **方法**：`validate()`、`toJson()`、`fromJson(value)`。

#### 为什么这样设计

把最终答复独立于思考和工具调用，调用方过滤 `isinstance(turn, Answer)` 就能准确取出面向用户的结论。

#### 用法

```python
answers = [t.content for t in ctx.turns if isinstance(t, Answer)]
```

#### 明确不做什么

- 不混入推理文本或工具执行轨迹；具体产品运行时（如 `NativeHarness`）在无工具调用时会拒绝空最终答复，不伪造空结果。

---

## 三、工具调用基类、状态与具体类型

### 10. `ToolCall`

**入口**：`from agentrig import Status, ToolCall`（`ToolCall` 为抽象基类，继承 `TurnContext`）

#### 契约

- **`ToolCall(call_id: str, status: Status, error: str | None = None, *, id: str | None = None)`**
  - 属性：`call_id: str`（非空关联 ID）、`status: Status`、`error: str | None`。
  - 只记录完整调用响应，构造时接受 `SUCCEEDED`、`FAILED`、`CANCELLED`、`REJECTED`、`UNSUPPORTED`、`TIMEOUT`。JSON 以成员名的小写形式保存状态（如 `succeeded`、`timeout`），不使用整数 `.value`；`fromJson` 显式解码，既有四种终态字符串保持可读。详见[待迁移的设计契约](../../AGENT.md#31a-统一执行状态)。
  - 静态方法：`validateJsonValue(value)` 递归校验严格 JSON 合法性（拒绝非有限浮点、非字符串键及非 JSON 对象），供 `GrepToolCall` 与 `CustomToolCall` 共用。
  - 公共校验：`SUCCEEDED` 时 `error` 必须为 `None`；当 `error` 不为 `None` 时必须为非空字符串。

#### 为什么这样设计

把执行出错（`FAILED`）和策略拦阻（`REJECTED`）分开，审计时一眼就能分辨是环境故障还是权限边界按预期挡住了越界请求。

#### 明确不做什么

- 基类不提供无类型的 `args: dict` / `result: Any`，具体标准工具各自声明强类型字段。

---

### 11 至 19. 八种标准工具调用与 `CustomToolCall`

以下 9 个具体子类均继承 `ToolCall`，均支持关键字参数 `*, id: str | None = None`，并实现 `validate()`、`toJson()` 与 `fromJson()`。

#### 11. `ReadToolCall`
- **JSON type**：`"read"`
- **签名**：`ReadToolCall(call_id, status, path, content, truncated, offset=None, limit=None, error=None, *, id=None)`
- **专属字段**：`path: Path`、`content: str`、`truncated: bool`（严格 `bool`）、`offset: int | None`（若提供须为非负整数 `>= 0`）、`limit: int | None`（若提供须为非负整数 `>= 0`）。
- **设计目的**：完整记录一次读文件的路径、行范围与截断状态，回放时能清楚看到模型实际读了哪一段。

#### 12. `WriteToolCall`
- **JSON type**：`"write"`
- **签名**：`WriteToolCall(call_id, status, path, content, existed=None, output="", error=None, *, id=None)`
- **专属字段**：`path: Path`、`content: str`、`existed: bool | None`（写入前文件是否已存在）、`output: str`。
- **设计目的**：通过 `existed` 区分新建文件与覆盖既有文件。

#### 13. `EditToolCall`
- **JSON type**：`"edit"`
- **签名**：`EditToolCall(call_id, status, path, line, before, after, error=None, *, id=None)`
- **专属字段**：`path: Path`、`line: int`（严格 `int` 且 `>= 1`）、`before: str`、`after: str`。
- **设计目的**：用结构化行号和前后片段保留局部替换记录，方便变更审阅。

#### 14. `GrepToolCall`
- **JSON type**：`"grep"`
- **签名**：`GrepToolCall(call_id, status, pattern, matches, truncated, path=None, include=None, error=None, *, id=None)`
- **专属字段**：`pattern: str`、`matches: tuple[Mapping[str, JsonValue], ...]`（构造时接受 `list`/`tuple` 并深拷贝冻结为元组，复用 `ToolCall.validateJsonValue` 校验）、`truncated: bool`、`path: Path | None`、`include: str | None`。
- **设计目的**：结构化记录按内容检索的条件、命中条目和截断状态。

#### 15. `GlobToolCall`
- **JSON type**：`"glob"`
- **签名**：`GlobToolCall(call_id, status, pattern, path=None, matches=(), truncated=False, error=None, *, id=None)`
- **专属字段**：`pattern: str`、`path: Path | None`、`matches: tuple[Path, ...]`、`truncated: bool`。
- **设计目的**：将按文件名通配查找与按内容搜索分开，结果保持强类型 `Path`。

#### 16. `WebFetchToolCall`
- **JSON type**：`"webfetch"`
- **签名**：`WebFetchToolCall(call_id, status, url, format=None, content="", content_type=None, truncated=False, error=None, *, id=None)`
- **专属字段**：`url: str`、`format: str | None`、`content: str`、`content_type: str | None`、`truncated: bool`。
- **设计目的**：保留外部网页抓取的来源 URL、请求格式、响应类型和截断状态。

#### 17. `SubagentToolCall`
- **JSON type**：`"subagent"`
- **签名**：`SubagentToolCall(call_id, status, agent_type, description, prompt, output="", task_id=None, error=None, *, id=None)`
- **专属字段**：`agent_type: str`、`description: str`、`prompt: str`、`output: str`、`task_id: str | None`。
- **设计目的**：当 OpenCode 等产品内部委派子代理时，把委派指令和汇总结果留在主历史中，不变成黑盒。

#### 18. `BashToolCall`
- **JSON type**：`"bash"`
- **签名**：`BashToolCall(call_id, status, command, stdout, stderr, workdir=None, input=None, exit_code=None, error=None, *, id=None)`
- **专属字段**：`command: str`、`stdout: str`、`stderr: str`、`workdir: Path | None`、`input: str | None`（无标准输入时规范值为 `None`）、`exit_code: int | None`（严格 `int`）。
- **设计目的**：标准命令执行记录，同时也是 `NativeHarness` 内置工具 `run_command` 对应的轮次类型。

#### 19. `CustomToolCall`
- **入口**：`from agentrig import CustomToolCall`（JSON `"type"` 为 `"custom"`）
- **签名**：`CustomToolCall(call_id, status, harness_name, name, request, response, error=None, *, id=None)`
- **专属字段**：`harness_name: str`（非空产品名）、`name: str`（非空工具名）、`request: Mapping[str, JsonValue]`、`response: Mapping[str, JsonValue]`（必须为 JSON 对象并复用基类 `ToolCall.validateJsonValue` 校验）。
- **为什么这样设计**：遇到某家产品私有工具或 MCP 工具时，硬塞进上述 8 个标准类型会扭曲含义，直接丢弃又会损失历史。`CustomToolCall` 带 `harness_name` 命名空间和严格 JSON 校验，在不污染标准工具集的前提下保留完整原始输入输出。
- **明确不做什么**：不应用来替代本可归入 8 个标准 `ToolCall` 的常见操作，也不接受不可序列化的 Python 对象。

#### 工具调用遍历示例

```python
from agentrig import BashToolCall, CustomToolCall, Status, ToolCall

for turn in ctx.turns:
    if isinstance(turn, BashToolCall):
        print(f"$ {turn.command} -> exit={turn.exit_code} ({turn.status.value})")
    elif isinstance(turn, CustomToolCall):
        print(f"[{turn.harness_name}:{turn.name}] status={turn.status.value}")
    elif isinstance(turn, ToolCall) and turn.status is not Status.SUCCEEDED:
        print(f"工具异常: {type(turn).__name__}: {turn.error}")
```
