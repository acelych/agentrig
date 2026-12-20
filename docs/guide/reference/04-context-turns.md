# 四、上下文与轮次模型

本节介绍 `agentrig/utils/context.py` 中的上下文与轮次类型，以及 `agentrig/utils/misc.py` 中的 `File`、`FileType` 与公共 `Status`；这些类型均从根包 `agentrig` 导出：

- **上下文与工具声明**：`AgentContext`、`PersistContext`、`ToolDesc`、`CustomToolDesc`
- **轮次基类与核心内容**：`TurnContext`、`Prompt`、`File`、`FileType`、`Reasoning`、`ReasoningState`、`Answer`、`Compaction`
- **工具调用基类与状态**：`ToolCall`、公共 [`Status`](03-runtime.md#3-status)
- **标准工具调用与自定义兜底**：`ReadToolCall`、`WriteToolCall`、`EditToolCall`、`GrepToolCall`、`GlobToolCall`、`WebFetchToolCall`、`SubagentToolCall`、`BashToolCall`、`SkillToolCall`、`CustomToolCall`

整套模型让对话和工具轨迹归调用方所有，并且独立于具体执行产品，既可以直接存盘回放，也可以在产品间转移。

---

## 一、上下文与工具声明

### 1. `AgentContext`

**入口**：`from agentrig import AgentContext`

#### 契约

- **构造方法**：`AgentContext(*, persist: PersistContext | None = None, turns: list[TurnContext] | None = None)`

  传入的 `persist` 按值复制。`PersistContext` 构造及 `merge()` 时按顺序复制工具声明和嵌套参数。会话建立自己的 `turns` 列表并接管其中的原记录。调用方可以保留引用；要从已有会话另开分支，请用 `fork()`，不要把同一条记录同时放入两个会话。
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
from agentrig import AgentContext, PersistContext

ctx = AgentContext(persist=PersistContext(instructions=["仅使用标准库。"]))
branch = ctx.fork()  # 新 id、revision=0、独立 lock，与 ctx 互不影响
ctx.save()
restored = AgentContext.load(ctx.id)
```

#### 使用约定

- `revision` 由加载与保存流程维护。
- 所有 Harness 读取传入的 `ctx`，将本轮增量直接合入它。执行失败不自动恢复旧历史，也不自动保存文件。需要独立起点时在运行前 `fork()`。
- 上层应用直接编辑 `turns`，并决定上下文裁剪或压缩策略。

---

### 2. `PersistContext`

**入口**：`from agentrig import PersistContext`

#### 契约

- **构造方法**：`PersistContext(system=None, instructions=None, tools=None, skills=None)`。缺省时，基础提示词为 `None`，其余字段分别是本实例的空列表或空字典。
- **属性**
  - `system: str | None`：基础系统提示词。留空时，具体 Harness 可以使用产品默认值。
  - `instructions: list[str | Path]`：按投放顺序交错排列正文和文件路径。
  - `tools: list[ToolDesc]`：工具的有序声明。给使用者的操作说明放在 `instructions` 中。
  - `skills: dict[str, tuple[str, str | Path]]`：技能名映射到简短提示和内联正文或位置。路径可以指向技能目录。
- **方法**：`validate()`、`toJson()`、`fromJson(value)`（类方法）。`merge(source)` 就地合入增量：非 `None` 的 `system` 替换原值，指导与声明按序追加，技能按名更新。反复合入同一份指导会得到多份正文。

#### 为什么这样设计

将跨轮次持续生效的背景约定和按时间累积的 `turns` 分开，各产品在投影时可以直接把持久背景放进系统消息，而不用把它伪装成一条假的用户输入。

#### 用法

```python
from pathlib import Path
from agentrig import PersistContext

persist = PersistContext(
    system="你负责核对发版条件。",
    instructions=["运行环境为 Python 3.12。", Path("AGENTS.md"), "只报告未通过项。"],
    skills={"release-check": ("发版前核对清单", Path("skills/release-check"))},
)
```

#### 职责归属

`PersistContext` 保存跨轮背景，`Prompt` 保存本轮指令与附件。`"AGENTS.md"` 本身是九个字符的正文，`Path("AGENTS.md")` 才表示文件。保存时路径编码为 `{"path": "AGENTS.md"}`，加载后仍是 `Path`，不会顺便把当天的文件内容存下来。

---

### 3. `ToolDesc`

**入口**：`from agentrig import ToolDesc`

#### 契约

- **构造方法**：`ToolDesc(name=None, description=None, parameters=None, strict=None, defer_loading=None)`。
- **属性**：名称和说明是可选字符串；`parameters` 为可选 JSON Schema 对象。`strict`、`defer_loading` 各自可取 `True`、`False`、`None`。
- **值的归属**：构造和 `toJson()` 导出时，`parameters` 与子类的 `custom` 通过 `Json.copy` 隔离嵌套数据。编辑原始参数或导出字典不会改动声明；直接编辑声明本身仍会影响引用它的上下文。
- **方法**：`validate()`、`toJson()`、`fromJson(value)`（类方法）。

#### 为什么这样设计

“这个工具能接收哪些参数”和“本轮是否调用了这个工具”是两个问题。比如查验一次发版，可能声明了查版本号的工具，但模型从已有日志就找到了版本号。此时有 `ToolDesc`，未必有对应的 `ToolCall`。

#### 用法

```python
from agentrig import ToolDesc

lookup = ToolDesc(
    name="lookup_version",
    description="查询指定包的已发布版本。",
    parameters={"type": "object", "properties": {"package": {"type": "string"}}},
    strict=False,
)
persist.tools.append(lookup)
```

#### 使用约定

`strict=False` 与没有提供 `strict` 是不同声明。写入声明不会自动注册回调、连接服务器或改变命令权限，实际可用能力取决于 Harness。

---

### 4. `CustomToolDesc`

**入口**：`from agentrig import CustomToolDesc`

#### 契约

- **构造方法**：`CustomToolDesc(harness, custom, *, name=None, description=None, parameters=None, strict=None, defer_loading=None)`。
- **属性**：继承 `ToolDesc`，增加非空产品名 `harness` 与产品专用 JSON 字典 `custom`。
- **方法**：`validate()`、`toJson()`、`fromJson(value)`（类方法）。

#### 为什么这样设计

有些工具直接接受符合指定文法的文本。若把它改写成只有一个 `text` 参数的函数，模型就得额外输出一层 JSON，重放出来的调用协议已经变了。把文法留给原产品解释，公共层仍然可以按名称查看和编辑这条声明。

#### 用法

```python
from agentrig import CustomToolDesc

version = CustomToolDesc(
    harness="acme", name="select_version",
    custom={"format": {"syntax": "regex", "definition": r"v[0-9]+"}},
)
```

#### 使用约定

`acme` 是示例产品。只在 `custom` 中放专用字段，名称等通用信息不要重复填写。不能忠实表达该协议的产品应明确拒绝。

---

## 二、轮次基类与核心内容

### 5. `TurnContext`

**入口**：`from agentrig import TurnContext`

#### 契约

抽象基类（`ABC`）。每条 `UPDATED` 事件的 `turn` 和 `result.getTurns()` 列表中的对应元素，都引用历史中的原记录。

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

#### 使用约定

每个 `TurnContext` 都是经过校验的完整语义记录，流式接口以完整 turn 为交付单位。

---

### 6. `Prompt`

**入口**：`from agentrig import Prompt`（继承 `TurnContext`，JSON `"type"` 为 `"prompt"`）

#### 契约

- **构造方法**：`Prompt(content: str | list[str | Path | File | set[str]], *, id: str | None = None)`。
- **属性**：`content: str | list[str | File | set[str]]`。列表保序，集合内按技能名稳定展开。
- **方法**
  - `fromInput(value: Prompt | str | list[str | Path | set[str]]) -> Prompt`（静态方法）：规范化输入。旧元组和分列式存档须由应用迁移。
  - `validate()`、`toJson()`、`fromJson(value)`。

#### 为什么这样设计

既保留了 `agent.run(ctx, "一句话指令")` 的简洁写法，又允许复杂调用传入附件路径和本轮技能，而底层产品始终只需要面对强类型的 `Prompt`。

#### 用法

```python
from pathlib import Path
from agentrig import Prompt

p = Prompt([Path("docs/AGENT.md"), "核对接口变更", {"api-review"}])
```

#### `File` 与 `FileType`

**入口**：`from agentrig import File, FileType`（定义于 `agentrig/utils/misc.py`）

- **`FileType(str, Enum)`**：`UNKNOWN = "unknown"`、`TEXT = "text"`、`IMAGE = "image"`、`PDF = "pdf"`。
- **`File(path: Path)`**（不可变值对象，`@dataclass(frozen=True, slots=True)`）：
  - **字段**：
    - `path: Path`：构造时立即按进程当前目录 `resolve(strict=True)` 解析的普通文件绝对路径（缺失或非普通文件立即报错）。
    - `type: FileType`：构造时按后缀初判的文件类别（`.png`/`.jpg`/`.jpeg`/`.webp` 为 `IMAGE`，`.pdf` 为 `PDF`，`.txt`/`.md`/`.markdown`/`.csv`/`.json`/`.svg` 为 `TEXT`，其余为 `UNKNOWN`）。
  - **内容读取与无缓存编码方法**（每次调用均按 `self.path` 读取当前文件字节，不缓存文件内容或编码结果）：
    - `read() -> tuple[str, str]`：读取当前字节并按魔数与结构完整性核验真实格式——支持 PNG（核验签名、`IHDR`、非空 `IDAT`、`IEND` 及各 chunk CRC32）、JPEG（核验 SOI/EOI）、WebP（核验 RIFF 长度与 `VP8 `/`VP8L`/`VP8X`）、PDF（核验 `%PDF-1.0`..`%PDF-2.0` 头与 `%%EOF` 尾），二进制媒体返回 `(ascii_base64, mime)`；否则按 UTF-8 文本解码，拒绝非法控制字符及伪装成保留媒体 Data URL 头的文本，返回 `(text, "text/plain")`；文件缺失、损坏或未知二进制格式抛出 `ValueError`。
    - `toBase64() -> str`：读取当前文件字节并返回 ASCII Base64 字符串。
    - `toDataUrl() -> str`：基于 `read()` 返回二进制媒体的 `data:<mime>;base64,<encoded>` 字符串；若当前内容为纯文本则抛出 `ValueError`。
  - **归属与使用边界**：存档中的文件项仅保存类型标记和绝对路径，加载时重新检查普通文件存在，发送时按当前字节核验真实格式。`HarnessSerializer` 直接调用 `File` 方法读取和编码，仅在外部 CLI `-f`、沙箱路径核对与 JSON 存档等系统路径边界使用 `file.path`。需要重现旧版本内容时，应用负责保留对应文件。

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

#### 职责归属

`Reasoning` 表达推理内容，面向用户的答复使用 `Answer`。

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

#### 使用约定

推理与工具轨迹分别使用 `Reasoning` 和 `ToolCall`。具体产品负责校验答复有效性，例如 Native 在无工具调用时要求非空最终答复。

---

### 补充：`Compaction`

`Compaction(content, replaces_through, continuation=None, *, id=None)` 保存一段会话摘要、被替代历史前缀的末条 ID，以及可能存在的自动续跑提示。`replaces_through` 必须能指向本列表中更早的一条记录。

例如，前三轮排查产生了很长的日志，第四轮还在等一个测试结果。压缩可以概括前三轮并保留第四轮。存盘时原日志仍在；下次向模型投影时先确定有效历史，不再读取已经被替代的旧附件。手工删掉作为边界的记录后，必须一并修正引用。

## 三、工具调用基类、状态与具体类型

### 10. `ToolCall`

**入口**：`from agentrig import Status, ToolCall`（`ToolCall` 为抽象基类，继承 `TurnContext`）

#### 契约

- **`ToolCall(call_id: str, status: Status, error: str | None = None, *, id: str | None = None)`**
  - 属性：`call_id: str`（非空关联 ID）、`status: Status`、`error: str | None`。
  - 只记录完整调用响应，构造时接受 `SUCCEEDED`、`FAILED`、`CANCELLED`、`REJECTED`、`UNSUPPORTED`、`TIMEOUT`。JSON 以成员名的小写形式保存状态（如 `succeeded`、`timeout`），`fromJson` 按合法集合显式解码。详见[设计契约](../../AGENT.md#31a-统一执行状态)。
  - 公共校验：`SUCCEEDED` 时 `error` 必须为 `None`；当 `error` 不为 `None` 时必须为非空字符串。

#### 为什么这样设计

把执行出错（`FAILED`）和策略拦阻（`REJECTED`）分开，审计时一眼就能分辨是环境故障还是权限边界按预期挡住了越界请求。

#### 职责归属

基类保存调用身份与终态，具体标准工具声明与操作对应的强类型字段。

---

### 11 至 20. 九种标准工具调用与 `CustomToolCall`

以下具体子类均继承 `ToolCall`，均支持关键字参数 `*, id: str | None = None`，并实现 `validate()`、`toJson()` 与 `fromJson()`。

#### 11. `ReadToolCall`
- **JSON type**：`"read"`
- **签名**：`ReadToolCall(call_id, status, path, content, truncated, offset=None, limit=None, error=None, *, id=None)`
- **专属字段**：`path: Path`、`content: str | list[str | File]`、`truncated: bool`、`offset: int | None`、`limit: int | None`。范围参数须为非负整数。工具读取的图片、PDF 保留在原调用的回执中，不追加用户输入。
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
- **专属字段**：`pattern: str`、`matches: tuple[Mapping[str, JsonValue], ...]`（构造时接受 `list`/`tuple`，用 `Json.copy` 复制各项后保存为元组）、`truncated: bool`、`path: Path | None`、`include: str | None`。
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
- **签名**：`SubagentToolCall(call_id, status, agent_type, description, prompt, output="", session_id=None, error=None, *, requested_session_id=None, id=None)`
- **请求**：`agent_type: str`、`description: str`、`prompt: str`、`requested_session_id: str | None`。最后一项记录明确指定的会话编号。`None` 表示请求没有指定编号，不据此推断是否复用了历史。
- **结果**：`output: str`、`session_id: str | None`。`call_id` 标记一次调用，实际返回的 `session_id` 用于查 `result.subagent_ctxs`，不等于公共 `AgentContext.id`。两个会话编号分别保存，失败时可能只有请求编号。
- **查找历史**：先判断 `call.session_id` 是否非空，再调用 `result.getTurns(call.session_id)`。传 `None` 会读主会话。要在另一进程恢复子会话，见[保存编号对照](../04-context.md#要把哪几份记录交给下一班)。

#### 18. `BashToolCall`
- **JSON type**：`"bash"`
- **签名**：`BashToolCall(call_id, status, command, stdout, stderr, workdir=None, input=None, exit_code=None, error=None, *, id=None)`
- **专属字段**：`command: str`、`stdout: str`、`stderr: str`、`workdir: Path | None`、`input: str | None`（无标准输入时规范值为 `None`）、`exit_code: int | None`（严格 `int`）。
- **设计目的**：标准命令执行记录，同时也是 `NativeHarness` 内置工具 `run_command` 对应的轮次类型。

#### 19. `SkillToolCall`
- **JSON type**：`"skill"`
- **签名**：`SkillToolCall(call_id, status, name, output, directory=None, error=None, *, id=None)`
- **专属字段**：技能名 `name`、实际工具响应 `output`、可选基目录 `directory`。
- **设计目的**：能从记录中分清“看过技能目录”“调用技能工具取得说明”和“执行目录里的脚本”。只有第二件事记作技能工具调用，脚本执行另记。

#### 20. `CustomToolCall`
- **入口**：`from agentrig import CustomToolCall`（JSON `"type"` 为 `"custom"`）
- **签名**：`CustomToolCall(call_id, status, harness_name, name, request, response, error=None, *, id=None)`
- **专属字段**：`harness_name: str`（非空产品名）、`name: str`（非空工具名）、`request: Mapping[str, JsonValue]`、`response: Mapping[str, JsonValue]`（必须为 JSON 对象，通用值校验与复制由 `Json` 提供）。
- **为什么这样设计**：遇到某家产品私有工具或 MCP 工具时，硬塞进标准类型会扭曲含义，直接丢弃又会损失历史。`CustomToolCall` 带 `harness_name` 命名空间和严格 JSON 校验，在不污染标准工具集的前提下保留完整原始输入输出。
- **适用范围**：可归一的操作使用标准 `ToolCall`；产品专属结构使用 `CustomToolCall`，请求和响应须为合法 JSON 对象。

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
