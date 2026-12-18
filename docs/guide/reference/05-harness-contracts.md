# 五、Harness 扩展契约与内置产品

本节涵盖产品适配层的全部 14 个类，分成三组：

- **通用扩展契约**：`RequiredPath`、`HarnessFactory`、`Harness`、`HarnessState`、`HarnessSerializer`、`HarnessContext`（导出于 `agentrig.harness`）
- **内置 Native 产品**：`NativeHarnessFactory`、`NativeHarness`、`NativeSerializer`、`NativeContext`（位于 `agentrig.harness.native`）
- **内置 OpenCode 产品**：`OpenCodeHarnessFactory`、`OpenCodeHarness`、`OpenCodeSerializer`、`OpenCodeContext`（位于 `agentrig.harness.entry.opencode`）

---

## 一、通用扩展契约

### 1. `RequiredPath`

**入口**：`from agentrig.harness import RequiredPath`（定义于 `agentrig/harness/base.py`）

#### 契约

不可变数据类（`@dataclass(frozen=True)`），供 `HarnessFactory.getRequiredPaths()` 向 `AgentConfigBuilder.build()` 声明沙箱路径需求与资源归属。

- **字段**
  - `path: Path`：目标路径，自动将非空字符串转为 `Path`。
  - `writable: bool = False`：沙箱内是否可写（严格 `bool`）。
  - `owned: bool = False`：是否由本次构建的 `AgentConfig` 预创建、独占拥有并在关闭时删除（严格 `bool`）。
- **构造校验**：`owned=True` 时，必须同时满足 `writable=True`、`path.is_absolute()` 且路径组件中不含 `".."`。

#### 为什么这样设计

外部 CLI 在沙箱里既需要只读的系统依赖（动态库、CA 证书、可执行文件），也需要独占的可写缓存目录。`RequiredPath` 用三个字段把权限和生命周期归属一次表达清楚，方便 `AgentConfigBuilder.build()` 统一预建和回滚，退出时由 `EnvConfig` 统一删除。

#### 用法

```python
from pathlib import Path
from agentrig.harness import RequiredPath

ro_bin = RequiredPath(Path("/usr/bin/my-agent"), writable=False, owned=False)
owned_cache = RequiredPath(home_cache / "my-agent" / run_id, writable=True, owned=True)
```

#### 使用约定

- `owned=True` 要求路径可写。
- 目录创建与回收分别由 `build()` 和 `AgentConfig.close()` 管理。

---

### 2. `HarnessFactory`

**入口**：`from agentrig.harness import HarnessFactory`（定义于 `agentrig/harness/base.py`）

#### 契约

无状态抽象工厂基类（`ABC`），所有接口均为类方法，不在运行期被实例化或长期持有。

- **类属性**：`name: str = ""`，产品唯一标识名。
- **必须实现的类方法**
  - `validate(cls, builder: AgentConfigBuilder) -> None`：校验产品所需的选项、供应商、模型兼容度与运行环境；不符合时直接报错，且错误信息只列字段名不泄露密钥值。
  - `setCfgBuilderOptions(cls, cfg_builder: AgentConfigBuilder, default: bool = False) -> None`：直接配置原 Builder。`False` 只补齐缺失的非交互选项，不读取本机配置；`True` 还导入本机配置。工厂先读取并校验，再写入选项、供应商和模型。不得修改环境或 CLI 工具声明。
  - `createHarness(cls, config: AgentConfig) -> Harness`：根据已冻结的 `AgentConfig` 创建对应的 `Harness`。
- **可选覆写的类方法**
  - `getProvidedModelList(cls) -> tuple[ModelSpec, ...]`：默认返回 `()`。
  - `getHarnessOptions(cls) -> Mapping[str, object] | None`：默认返回 `None`。
  - `canExecuteCommands(cls, builder: AgentConfigBuilder) -> bool`：核验当前 Builder 选项是否已实际授予命令执行能力。`builder.clits` 非空时，`Agent(builder)` 在创建工具前检查此权限。默认返回 `False`。
  - `getRequiredPaths(cls, env_vals: Mapping[str, str], home_cache: Path) -> tuple[RequiredPath, ...]`：仅在 `"sandbox"` 模式下由 `build()` 调用，默认返回 `()`。
- **内置共享工具类方法**
  - `getPosixRuntimePaths(cls, executable: Path) -> tuple[RequiredPath, ...]`：为外部二进制自动收集只读依赖路径，包括目标可执行文件及其真实路径、multiarch 共享库目录、ELF 动态链接器、默认 SSL/TLS CA 证书及 DNS 配置文件（`/etc/resolv.conf`、`/etc/hosts`、`/etc/nsswitch.conf`、`/etc/gai.conf`），自动过滤 `/`、`/proc`、`/dev` 与 `Path.home()`。

#### 为什么这样设计

工厂保持无状态且只通过 `agentrig.harness.__all__` 显式发现，避免了隐式全局注册表带来的加载顺序和隐蔽副作用。共享的 `getPosixRuntimePaths()` 让每个新产品不必重复排查 Linux 沙箱依赖，同时统一守住不暴露宿主家目录的底线。

#### 职责归属

- Factory 在构造期完成校验和产品装配，运行对象通过 `AgentConfig` 读取配置。
- 缓存资源按当前 Agent 所需的独占子目录精确声明。

---

### 3. `Harness` 与 4. `HarnessState`

**入口**：`from agentrig.harness import Harness, HarnessState`（定义于 `agentrig/harness/base.py`）

#### 契约

- **`HarnessState(str, Enum)`**：`READY = "ready"`、`RUNNING = "running"`、`CLOSING = "closing"`、`CLOSED = "closed"`、`FAULTED = "faulted"`。
- **`Harness(cfg: AgentConfig, serializer: HarnessSerializer)`（`ABC`）**
  - `cfg` 引用所属 Agent 的运行配置。传入的无状态序列化器须支持深拷贝，副本由该 Harness 独占。
  - 字段：`cfg: AgentConfig`、`state: HarnessState`、`serializer: HarnessSerializer`。
  - **基类入口 `__call__(execution: Execution, actx: AgentContext, result: AgentResult) -> Status`**
    Agent 调用 `harness(execution, actx, result)`。基类检查参数和设施状态，拒绝重入。`actx` 已经校验，末尾暂存本轮 Prompt。进入 `RUNNING` 后投影输入，无法表达时返回 `UNSUPPORTED`。基类调用产品 `run`，核验返回的会话终态，退出时恢复 `READY`。主终态由 Agent 收尾后发布。
  - **产品实现 `run(execution: Execution, hctx: HarnessContext, emit) -> Status`**
    `hctx` 是本产品的原生输入。用传入的 `execution` 执行命令，按协议选择新内容交给 `emit`，最后返回主会话的产品状态。已知退出原因由产品解释，不能直接返回进程退出码。
  - **`tokenUsage(context: AgentContext, unit: str) -> int | None`**  
    在持锁且 `READY` 状态下校验上下文，复用执行时的输入投影，再调用 `self.serializer.tokenUsage(product, unit)`。合法会话不支持投影（`NotImplementedError`）或无法准确统计时返回 `None`；类型、内容等输入错误仍报错。
  - **`close() -> None`**  
    运行中调用抛出 `RuntimeError`；空闲时幂等将状态切至 `CLOSED`。

#### 在运行中报告进展

`emit(fragment, *, session_id=None) -> None` 由基类提供，仅在这次 `run` 内按顺序调用。主会话用 `emit(fragment)`，子会话用 `emit(fragment, session_id=child)`。一次子调用的结束状态来自父会话新增的 `SubagentToolCall`。`call_id` 区分调用，`session_id` 关联可复用的子历史。详见[交付顺序](../../AGENT.md#32-harness-通信契约)。

`fragment` 是原生片段。基类选定目标并调用 `deserialize`，即使后半段出错，也交付前面已经写入的记录。子会话先登记再通知，只报进展时不推断成功。产品无需接触公共历史或结果列表。

#### 扩展约定

- [一轮任务的调用顺序](03-runtime.md#源码导读从请求到收尾)说明了工作线程、产品协议和单条命令之间的关系。接入示例见[第 05 章](../05-extending-harness.md)。
- 运行环境始终通过同一 `AgentConfig` 读取。

---

### 5. `HarnessSerializer` 与 6. `HarnessContext`

**入口**：`from agentrig.harness import HarnessSerializer, HarnessContext`（定义于 `agentrig/harness/serializer.py`）

#### 契约

- **`HarnessContext(ABC)`**：产品私有上下文标记基类，仅在 `Harness` 与 `HarnessSerializer` 内部传递。
- **`HarnessSerializer(ABC)`**
  - `serialize(context: AgentContext, workspace: Path) -> HarnessContext`（抽象）：按 `workspace` 解析相对路径，将标准上下文投影为产品原生上下文；无法无损表达时抛出 `NotImplementedError`。Serializer 在宿主侧代表调用方读取显式写入 `AgentContext` 的材料，不受沙箱子进程白名单限制。
  - `deserialize(actx, hctx)`：调用方提供合法的目标上下文。只检查并合入新片段，按需核对它与已有记录的身份、顺序和引用关系，不重新验证整段历史，也不探测消费进度。
  - `tokenUsage(context: HarnessContext, unit: str) -> int | None`（抽象）：基于已投影的原生上下文计算指定单位的用量；无法准确计算时返回 `None`。
  - `_readFile(path: Path, workspace: Path) -> str`（受保护静态方法）：按 `workspace` 解释相对路径，校验为普通文件并以 UTF-8 读取正文，缺失或不可读直接报 `ValueError`。
  - `_resolveSkills(skills, workspace: Path, names=None) -> list[dict[str, str]]`（受保护静态方法）：默认处理 `persist.skills` 全部声明，提供 `names` 时只处理已登记的指定技能。内联正文使用 `content`，路径使用 `path`，后者必须指向存在的文件或目录。

#### 为什么这样设计

把协议翻译从执行循环里拆出来，使编解码规则可以在无网络、无子进程的单元测试里直接验证，也防止单个 `Harness` 类承担过多职责。

#### 返回约定

`deserialize()` 返回 `(本次常驻内容或 None, 新增 turn 引用列表或 None)`。单独导入完整会话时传入空目标；运行时只合入相对于 `actx` 的新片段。调用者不再把返回列表追加到 `actx.turns`。

---

## 二、内置 Native 产品

`Native` 是纯 Python 标准库直连 OpenAI 兼容 `/chat/completions` 接口的内置产品，零外部 CLI 依赖，只提供一个受 `Execution` 约束的命令执行工具 `run_command`。

### 7. `NativeHarnessFactory`

**入口**：`from agentrig.harness import NativeHarnessFactory`（定义于 `agentrig/harness/native/runtime.py`）

- **`name`**：`"native"`。
- **`setCfgBuilderOptions(cfg_builder, default=False)`**：普通选择无需补项。`default=True` 时将 `harness.options` 设为 `{"requestTimeout": 60, "allowedTools": []}`，保留已有供应商和模型。
- **`validate(builder)`**
  - 要求已选定 `model` 且所属 `provider` 存在；
  - `provider.api_format` 与 `model.api_format` 必须均为 `ApiFormat.OPENAI_COMPATIBLE`；
  - 若设置了 `model.effort`，要求非纯空白字符串（运行时将透传为请求体里的 `reasoning_effort` 字段）；
  - 校验当前 `sys.executable` 可执行且 `transport.py` 可读；
  - `harness.options` 只允许两个键：`requestTimeout`（有限正数，默认 `60` 秒，作用于单次 HTTP 请求）和 `allowedTools`（字符串列表，默认 `[]`，只接受 `NativeHarness.KNOWN_TOOLS` 中的成员）。
- **`getProvidedModelList()`**：返回 `()`。
- **`getHarnessOptions()`**：返回 `{"allowedTools": ["run_command"]}`。
- **`canExecuteCommands(builder)`**：检查 `builder.harness.options().get("allowedTools", ())` 中是否包含 `"run_command"`。
- **`getRequiredPaths(env_vals, home_cache)`**：组合 `getPosixRuntimePaths(sys.executable)` 与当前 Python 标准库、库目录及 `transport.py` 的只读路径；不请求任何可写或 `owned` 目录。
- **`createHarness(config)`**：返回 `NativeHarness(config, NativeSerializer())`。

### 8. `NativeHarness`

**定义位置**：`agentrig/harness/native/runtime.py`（继承 `Harness`）

- **类常量与辅助方法**
  - `RUN_COMMAND = "run_command"`
  - `KNOWN_TOOLS = (RUN_COMMAND,)`
  - `DEFINITIONS`：`run_command` 的 function schema 定义。
  - `definitions(allowed) -> list[dict]`（类方法）：按白名单返回暴露给模型的工具 schema 列表。
- **`run(execution, hctx, emit)`**
  1. 通过独立子进程 `agentrig/harness/native/transport.py` 经 `execution.execute(...)` 发起单次 HTTP 请求，既受 `requestTimeout` 控制，也能随时响应 `Execution.cancel()`；
  2. 用 `NativeSerializer.parseCompletion()` 校验响应终态（拒绝 `"length"`、`"content_filter"` 与空答复）；
  3. 未知工具或非法参数记为 `REJECTED`/`FAILED` 并回传；合法 `run_command` 交由 `execution.execute(argv, stdin=input)` 执行。请求与回执配对后用 `emit` 提交原生消息，再继续请求模型；
  4. 收到完整回复后用 `emit` 提交原生回复，返回 `SUCCEEDED`。Serializer 负责还原 `Reasoning`（如有）和 `Answer`。
- **为什么这样设计**：只保留无 shell 的 `run_command(argv, input)` 一个工具，既保留了 POSIX 命令行的表达力，又让命令执行隔离边界集中在 `Execution` 一处。

### 9. `NativeSerializer`

**定义位置**：`agentrig/harness/native/serializer.py`（继承 `HarnessSerializer`）

- `serialize(context, workspace) -> NativeContext`：把 `persist` 与历史 `turns` 投影为 OpenAI `messages` 列表；若历史中包含 `Native` 不支持的工具类型，抛出 `NotImplementedError`。
- `deserialize(actx, hctx)`：把提供的 Native 消息合入目标，返回本次变化。
- `tokenUsage(context: NativeContext, unit: str) -> int | None`：当前返回 `None`。
- **协议解析与校验**（文本解码统一调用 `Json.loads`）
  - `parseToolArguments(arguments)`：要求工具参数为严格 JSON 对象；
  - `validateRunCommand(arguments)`：只允许 `argv`（非空无 `\0` 的 UTF-8 字符串数组）和可选 `input`（无 `\0` 的 UTF-8 字符串）；
  - `partialAssistantMessage(body)`：在部分失败响应中安全提取已有的 `reasoning_content` / `reasoning` 与 `content`；
  - `parseCompletion(body)`：校验 `choices[0]`、`finish_reason`（仅 `"stop"` 或 `"tool_calls"`）、兼容 `reasoning_content` 与 `reasoning`、将非空 `refusal` 明确判为模型拒答失败、拒绝非空旧版 `function_call`、宽容忽略其他无害扩展元数据，并禁止 `"stop"` 伴随未决工具调用或无工具调用却无有效文本。

### 10. `NativeContext`

**定义位置**：`agentrig/harness/native/serializer.py`（继承 `HarnessContext`）

- **构造方法与属性**：`NativeContext(messages)`，仅保存 `self.messages: list[dict]`。
- **为什么这样设计**：`Native` 是无状态 HTTP 请求循环，不需要在原生上下文里维护游标或去重表，保持纯粹的 `messages` 投影就足够清晰。

---

## 三、内置 OpenCode 产品

`OpenCode` 将本机安装的 `opencode` CLI 接入 AgentRig 的统一上下文、沙箱隔离和非交互约束，也是接入外部 Agent CLI 的完整参考实现。

### 11. `OpenCodeHarnessFactory`

**入口**：`from agentrig.harness import OpenCodeHarnessFactory`（定义于 `agentrig/harness/entry/opencode/runtime.py`）

- **`name`**：`"opencode"`。
- **类常量与定位／权限解析方法**
  - `VERSION_PATTERN`：匹配 `opencode --version` 的语义化版本正则 `v?(\d+)\.(\d+)\.(\d+)`。
  - `executable(env_vals: Mapping[str, str]) -> Path | None`（静态方法）：按给定环境的 `PATH` 解析 `opencode` 可执行文件路径。
   - `resolvePermissions(value, *, allow_ask=False, default_deny=False) -> object`（类方法）：递归校验并解析 OpenCode 非交互权限策略；导入默认配置时将 `"ask"` 转为 `"allow"`，运行期覆盖配置时自动补齐 `"*": "deny"` 兜底。
- **支持的 `harness.options`**
  - `agent: str`：可选 OpenCode agent 名称，默认 `"build"`；
  - `promptMode: "append" | "replace"`：系统提示词注入方式，默认 `"append"`；
  - `npmOffline: bool`：默认 `True`，npm 仅使用本地可用的依赖。需要在线安装依赖时可设置 `builder.harness.options({"npmOffline": False})`。该设置不控制模型联网或 OpenCode 版本更新；
   - `permissions: "allow" | "deny" | Mapping[str, ...]`：未导入默认且未配置时拒绝。直接传入 `"ask"` 校验失败。保持规则顺序，缺少 `*` 时前置拒绝兜底。`--auto` 处理主会话及新子会话，强制禁用 `question`。旧 `session_id` 的跨运行复用不保证重新应用权限或自动应答。
- **`setCfgBuilderOptions(cfg_builder, default=False)`**：普通选择只补齐 `npmOffline`。`default=True` 时依据宿主机 `os.environ` 定位 `XDG_CONFIG_HOME/opencode`（未设置时使用 `HOME/.config/opencode`），依次合并 `config.json`、`opencode.json` 和 `opencode.jsonc`，最后应用显式 `OPENCODE_CONFIG` 文件；支持 JSONC 注释与尾逗号，不消费 `cfg_builder.env.env_vals()`。将 `"ask"` 转为 `"allow"`，保留显式拒绝，没有权限声明时采用允许默认值；强制禁用 `question`。匹配本机模型后清空供应商表，写入模型和选项；`sandbox` 模式下跳过外部 `opencode` 探测。
- **`validate(builder)`**：校验 `opencode` 可执行文件、选项合法性、供应商与模型映射；当显式配置了 `providers` 时，要求选定 `model.effort` 属于 OpenCode overlay 支持的 7 档集合（`none` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`），未配置 `providers` 时由 OpenCode 按原生目录结合 `--variant` 解析。
- **`canExecuteCommands(builder)`**：按 `resolvePermissions(options.get("permissions", "deny"), default_deny=True)` 解析后核验是否放行 `bash` 命令执行（默认 `"deny"` 时返回 `False`）。
- **`getRequiredPaths(env_vals, home_cache)`**：除 `getPosixRuntimePaths(executable)` 外，还声明 `home_cache / "opencode" / "agent-<uuid>"` 独占可写子目录，用于存放本实例每轮独立的 `HOME`、`XDG_*`、`TMPDIR` 与临时引导文件。指定 `OPENCODE_CONFIG` 时只读授权文件及其解析路径。指定非 `:memory:` 的 `OPENCODE_DB` 时，数据库父目录须已存在、路径不经过符号链接且只含该数据库及其配套文件，整个父目录会以可写方式授权。
- **`createHarness(config)`**：返回 `OpenCodeHarness(config, OpenCodeSerializer())`。

### 12. `OpenCodeHarness`

**定义位置**：`agentrig/harness/entry/opencode/runtime.py`（继承 `Harness`）

- **`run(execution, hctx, emit)`** 按三步驱动外部 CLI：
  1. **准备隔离运行目录并导入会话**：在当前 Agent 的缓存目录内创建临时 `run-*` 子目录，生成配置 overlay（含供应商、模型与权限）和导出格式会话文件，通过 `execution.execute(["opencode", "import", ...])` 导入；
  2. **执行与观测缓存**：执行 `opencode run --format json --auto ...`，通过 stdin 传入消息，在 `on_stdout` 中将事件交给 `readEvent(line)` 缓存；NDJSON 无法可靠区分回答、压缩摘要和内部用户消息，因此此时不交付 turn。
  3. **导出核对与终态裁定**：运行结束或取消收尾时调用有界 `export`，核对导入消息和已观测 part，再分类交付普通输出与 `Compaction`。坏记录之前可验证的前缀保留；真实失败优先于不支持，取消后收尾不重启模型会话。临时目录在 `finally` 清理。
- **交付时机**：核对导出后才用 `emit` 提交本轮片段。主会话成功要求没有错误、末条是普通助手消息且 `finish="stop"`。恢复子会话时，先核对父会话的工具调用与子导出的 `id`、`parentID`。同一子会话只导出一次。子历史中途损坏时只交付此前完整的记录，调用结果仍看父代理收到的回执。没有回执时不补造结束通知。
- **续调记录**：`SubagentToolCall.requested_session_id` 保存请求里的 `task_id`，重放时只在原请求带有该参数时写回。`session_id` 来自回执的 `metadata.sessionId`。同一子会话的多次调用按各自的 `call_id` 报告结果。如果请求指定 A，实际返回 B，事件归 B。没有返回会话编号时，只在父会话记录这次调用。带有其他无法表达的参数（如 `command`）的完整调用仍用 `CustomToolCall` 保存。

### 13. `OpenCodeSerializer`

**定义位置**：`agentrig/harness/entry/opencode/serializer.py`（继承 `HarnessSerializer`）

- `serialize(context, workspace) -> OpenCodeContext`：把 `persist` 和历史 `turns` 编码为 OpenCode 可导入的会话文档；若包含 OpenCode 无法表达的字段（如非空 `BashToolCall.input` 或 `stderr`），抛出 `NotImplementedError`。
- `deserialize(actx, hctx)`：合入核验后的片段，压缩标记与摘要配对。完整的陌生工具用 `CustomToolCall` 保存，后面的回答照常读取。缺少工具名称、调用 ID 或必要回执时，保留此前的有效记录，后续回答不写入历史，主会话返回 `FAILED`。`completed` 的 `output` 可以是空字符串。子会话单独核对身份。
- `standardToolState(turn, now) -> tuple[str, dict]`（类方法）：正向将 8 种标准工具调用投影为 OpenCode 原生 `(tool_name, state)`，同时供 `serialize()` 正向编码与 `standardToolCall()` 无损往返校验复用。
- `standardToolCall(part, status, error)`：还原标准工具调用并回验无损往返，无法标准化时用 `CustomToolCall` 保留原生信息。
- `tokenUsage(context: OpenCodeContext, unit: str) -> int | None`：当前返回 `None`。

### 14. `OpenCodeContext`

**定义位置**：`agentrig/harness/entry/opencode/serializer.py`（继承 `HarnessContext`）

- **构造方法**：`OpenCodeContext(document, message, system, workspace, *, prompt_id=None, message_turn_ids=None)`。
- **属性**
  - `document: dict`：当前会话文档（含 `info` 与 `messages`）；
  - `message: str`：本轮发给 `opencode run` 的用户消息；
  - `system: str`：整理后的系统提示词；
  - `workspace: Path`：工作区路径；
  - `session_id: str`：会话 ID；
  - `event_error: bool`：流式输出中是否收到 `"type": "error"` 事件。
  - `prompt_id`：本轮调用方 Prompt 的身份，用于权威导出绑定。
  - `message_turn_ids`：本轮原生消息到公共 turn 身份的映射，键按导入顺序标识历史消息，用于核对导出前缀。
  - `export_ready: bool`：是否已取得并核验权威导出。
- **状态与辅助方法**
  - `readEvent(line: str) -> None`：校验并合并单行 NDJSON 事件（`text`、`reasoning`、`tool_use`、`step_start`、`step_finish`、`error`）；
  - `readExport(document: dict) -> None`：接收权威导出并核对已导入历史；反序列化按导出顺序核对已观测 part，后段缺失或变化时先保留已核验前缀再报错；
  - `mergePart(message: dict, part: dict) -> None`：将单个 OpenCode `part` 合并进会话消息，已消费的 part 必须与原值深相等；
  - `jsonEqual(left, right) -> bool`（类方法）：严格 JSON 结构深相等比较（区分 `bool` 与 `int`）。
- 观测证据用于核验，不代表消费进度。由 Harness 选择实际提交的范围。
