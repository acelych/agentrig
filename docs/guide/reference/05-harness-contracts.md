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
  - `default(cls, builder: AgentConfigBuilder) -> None`：向 `builder` 写入本产品的默认配置；不得改动 `builder.env` 下的字段。
  - `createHarness(cls, config: AgentConfig) -> Harness`：根据已冻结的 `AgentConfig` 创建对应的 `Harness`。
- **可选覆写的类方法**
  - `getProvidedModelList(cls) -> tuple[ModelSpec, ...]`：默认返回 `()`。
  - `getHarnessOptions(cls) -> Mapping[str, object] | None`：默认返回 `None`。
  - `canExecuteCommands(cls, builder: AgentConfigBuilder) -> bool`：核验当前 Builder 选项是否已实际授予命令执行能力（供 `Agent(builder, cli_tools=...)` 构造期前置拦截），默认返回 `False`。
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
  - 字段：`cfg: AgentConfig`、`state: HarnessState`、`serializer: HarnessSerializer`。
  - **模板方法 `run(execution: Execution, context: AgentContext, result: AgentResult, on_turn=None) -> AgentResult`**  
    统一执行参数检查、非阻塞锁检查（拒绝重入）、状态检查（仅 `READY` 可运行）、`context.validate()`、调用 `self.serializer.serialize(context, self.cfg.env.workspace)`（若抛出 `NotImplementedError` 则直接 `result.markUnsupported(...)`）、置位 `result.markRunning()` 并调用受保护钩子 `self._run(execution, product, result, on_turn=on_turn)`，检查终态合法性并在结束时恢复 `READY`。
  - **抽象保护方法 `_run(execution: Execution, context: HarnessContext, result: AgentResult, on_turn=None) -> AgentResult`**  
    注意第二个参数是已经过 `serialize()` 得到的 `HarnessContext`，而非原始 `AgentContext`。具体产品只需在这里完成协议交互、通过 `on_turn` 推送新轮次并设置 `result` 终态。
  - **`tokenUsage(context: AgentContext, unit: str) -> int | None`**  
    在持锁且 `READY` 状态下校验上下文，先调 `self.serializer.serialize(context, self.cfg.env.workspace)`，再把得到的 `HarnessContext` 传给 `self.serializer.tokenUsage(product, unit)`。
  - **`close() -> None`**  
    运行中调用抛出 `RuntimeError`；空闲时幂等将状态切至 `CLOSED`。

#### 为什么这样设计

把运行锁、状态机、输入校验、序列化前置检查和异常收口都放在 `Harness.run()` 模板方法里，各个具体产品就不会漏掉锁检查或状态恢复。同时基类刻意不在 `finally` 里代替子类调用 `deserialize()`，让不同协议的产品按自身节奏决定何时增量反序列化。

#### 扩展约定

- 具体产品实现 `_run()`，公开 `run()` 统一管理执行流程。
- 运行环境始终通过同一 `AgentConfig` 读取。

---

### 5. `HarnessSerializer` 与 6. `HarnessContext`

**入口**：`from agentrig.harness import HarnessSerializer, HarnessContext`（定义于 `agentrig/harness/serializer.py`）

#### 契约

- **`HarnessContext(ABC)`**：产品私有上下文标记基类，仅在 `Harness` 与 `HarnessSerializer` 内部传递。
- **`HarnessSerializer(ABC)`**
  - `serialize(context: AgentContext, workspace: Path) -> HarnessContext`（抽象）：按 `workspace` 解析相对路径，将标准上下文投影为产品原生上下文；无法无损表达时抛出 `NotImplementedError`。Serializer 在宿主侧代表调用方读取显式写入 `AgentContext` 的材料，不受沙箱子进程白名单限制。
  - `deserialize(source: HarnessContext) -> list[TurnContext]`（抽象）：从产品原生上下文提取尚未提交的标准 `TurnContext` 列表。
  - `tokenUsage(context: HarnessContext, unit: str) -> int | None`（抽象）：基于已投影的原生上下文计算指定单位的用量；无法准确计算时返回 `None`。
  - `_readFile(path: Path, workspace: Path) -> str`（受保护静态方法）：按 `workspace` 解释相对路径，校验为普通文件并以 UTF-8 读取正文，缺失或不可读直接报 `ValueError`。
  - `_resolveSkills(skills, workspace: Path, names=None) -> list[dict[str, str]]`（受保护静态方法）：`names=None` 时校验 `system.skills` 中全部路径存在且为文件或目录并解析返回元数据列表；提供 `names`（`Prompt.skills`）时校验每个名称均已注册并解析返回对应元数据列表。

#### 为什么这样设计

把协议翻译从执行循环里拆出来，使编解码规则可以在无网络、无子进程的单元测试里直接验证，也防止单个 `Harness` 类承担过多职责。

#### 返回约定

`deserialize()` 返回标准 `list[TurnContext]`，供 Agent 追加历史和流式交付。

---

## 二、内置 Native 产品

`Native` 是纯 Python 标准库直连 OpenAI 兼容 `/chat/completions` 接口的内置产品，零外部 CLI 依赖，只提供一个受 `Execution` 约束的命令执行工具 `run_command`。

### 7. `NativeHarnessFactory`

**入口**：`from agentrig.harness import NativeHarnessFactory`（定义于 `agentrig/harness/native/runtime.py`）

- **`name`**：`"native"`。
- **`default(builder)`**：将 `harness.name` 设为 `"native"`，并将 `harness.options` 设为 `{"requestTimeout": 60, "allowedTools": []}`。不读写全局 `config.json`，也不清空已有供应商。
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
- **`_run(execution, context, result, on_turn=None)`**
  1. 通过独立子进程 `agentrig/harness/native/transport.py` 经 `execution.execute(...)` 发起单次 HTTP 请求，既受 `requestTimeout` 控制，也能随时响应 `Execution.cancel()`；
  2. 用 `NativeSerializer.parseCompletion()` 校验响应终态（拒绝 `"length"`、`"content_filter"` 与空答复）；
  3. 若模型请求工具调用：未知工具或非法参数记为 `REJECTED`/`FAILED` 并回传；合法 `run_command` 交由 `execution.execute(argv, stdin=input)` 在当前 `host`/`sandbox` 环境中执行，生成 `BashToolCall` 经 `on_turn` 推送并继续下一轮；
  4. 收到终态文本后提交 `Reasoning`（如有）和 `Answer`，标记 `SUCCEEDED` 并写入 `result.text`。
- **为什么这样设计**：只保留无 shell 的 `run_command(argv, input)` 一个工具，既保留了 POSIX 命令行的表达力，又让命令执行隔离边界集中在 `Execution` 一处。

### 9. `NativeSerializer`

**定义位置**：`agentrig/harness/native/serializer.py`（继承 `HarnessSerializer`）

- `serialize(context, workspace) -> NativeContext`：把 `persist` 与历史 `turns` 投影为 OpenAI `messages` 列表；若历史中包含 `Native` 不支持的工具类型，抛出 `NotImplementedError`。
- `deserialize(source: NativeContext) -> list[TurnContext]`：将单次响应消息还原为标准 `TurnContext` 列表。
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
   - `permissions: "allow" | "deny" | Mapping[str, ...]`：非交互权限策略；未导入产品默认且未配置时为 `"deny"`。`validate()` 拒绝直接传入的 `"ask"`。规则按原顺序匹配，仅在缺少 `*` 时前置拒绝兜底。运行通过 `--auto` 自动应答主会话及本轮新建子会话的审批请求，并强制禁用 `question`，标量允许或通配规则不能重新启用它。旧 `task_id` 的跨运行复用不保证重新应用权限或自动应答。
- **`default(builder)`**：依据宿主机 `os.environ` 定位 `XDG_CONFIG_HOME/opencode`（未设置时使用 `HOME/.config/opencode`），依次合并 `config.json`、`opencode.json` 和 `opencode.jsonc`，最后应用显式 `OPENCODE_CONFIG` 文件；支持 JSONC 注释与尾逗号，不消费 `builder.env.env_vals()`。将所有 `"ask"` 权限转为 `"allow"`，保留显式拒绝，没有权限声明时采用允许默认值；强制禁用 `question`。清空 `builder.provider.providers({})` 后写入 `harness.name("opencode")`、本机默认模型（调用无参 `getProvidedModelList()` 匹配，`sandbox` 模式下跳过调用外部 `opencode`）与 `options`。
- **`validate(builder)`**：校验 `opencode` 可执行文件、选项合法性、供应商与模型映射；当显式配置了 `providers` 时，要求选定 `model.effort` 属于 OpenCode overlay 支持的 7 档集合（`none` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`），未配置 `providers` 时由 OpenCode 按原生目录结合 `--variant` 解析。
- **`canExecuteCommands(builder)`**：按 `resolvePermissions(options.get("permissions", "deny"), default_deny=True)` 解析后核验是否放行 `bash` 命令执行（默认 `"deny"` 时返回 `False`）。
- **`getRequiredPaths(env_vals, home_cache)`**：返回 `getPosixRuntimePaths(executable)` 加上一个位于 `home_cache / "opencode" / "agent-<uuid>"` 的 `RequiredPath(..., writable=True, owned=True)` 独占子目录，用于承载该实例隔离的 `HOME`、`XDG_*`、`TMPDIR` 与临时引导文件。
- **`createHarness(config)`**：返回 `OpenCodeHarness(config, OpenCodeSerializer())`。

### 12. `OpenCodeHarness`

**定义位置**：`agentrig/harness/entry/opencode/runtime.py`（继承 `Harness`）

- **`_run(execution, context, result, on_turn=None)`** 按三步驱动外部 CLI：
  1. **准备隔离运行目录并导入会话**：在当前 Agent 的缓存目录内创建临时 `run-*` 子目录，生成配置 overlay（含供应商、模型与权限）和导出格式会话文件，通过 `execution.execute(["opencode", "import", ...])` 导入；
  2. **执行与观测缓存**：执行 `opencode run --format json --auto ...`，通过 stdin 传入消息，在 `on_stdout` 中将事件交给 `readEvent(line)` 缓存；NDJSON 无法可靠区分回答、压缩摘要和内部用户消息，因此此时不交付 turn。
  3. **导出核对与终态裁定**：运行结束或取消收尾时调用有界 `export`，核对导入消息和已观测 part，再分类交付普通输出与 `Compaction`。坏记录之前可验证的前缀保留；真实失败优先于不支持，取消后收尾不重启模型会话。临时目录在 `finally` 清理。
- **交付时机**：本产品的 `stream/astream` 在权威 export 后交付，不能当作运行中的实时进度接口。摘要与内部续跑不进入最终答案。

### 13. `OpenCodeSerializer`

**定义位置**：`agentrig/harness/entry/opencode/serializer.py`（继承 `HarnessSerializer`）

- `serialize(context, workspace) -> OpenCodeContext`：把 `persist` 和历史 `turns` 编码为 OpenCode 可导入的会话文档；若包含 OpenCode 无法表达的字段（如非空 `BashToolCall.input` 或 `stderr`），抛出 `NotImplementedError`。
- `deserialize(source: OpenCodeContext) -> list[TurnContext]`：在权威 export 后消费已核验前缀，映射为 `Reasoning`、`Answer`、`Compaction`、标准或自定义工具记录。压缩标记与摘要配对，引用公共 turn 身份；无法表达的结构明确拒绝。
- `standardToolState(turn, now) -> tuple[str, dict]`（类方法）：正向将 8 种标准工具调用投影为 OpenCode 原生 `(tool_name, state)`，同时供 `serialize()` 正向编码与 `standardToolCall()` 无损往返校验复用。
- `standardToolCall(part, status, error) -> ToolCall | None`（类方法）：反向将 OpenCode 工具 part 还原为 8 种标准 `ToolCall` 之一（并回验 `standardToolState` 无损往返，无法无损表达时返回 `None` 交由 `deserialize()` 降级为 `CustomToolCall`）。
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
  - `existing_ids: set[str]`：运行前已存在的历史消息 ID，避免重复反序列化；
  - `consumed: set[tuple[str, str]]`：已反序列化并提交的 `(message_id, part_id)` 集合；
  - `event_error: bool`：流式输出中是否收到 `"type": "error"` 事件。
  - `prompt_id`：本轮调用方 Prompt 的身份，用于权威导出绑定。
  - `message_turn_ids`：本轮原生消息到公共 turn 身份的映射，只存于产品上下文。
  - `export_ready: bool`：是否已取得并核验权威导出。
- **状态与辅助方法**
  - `readEvent(line: str) -> None`：校验并合并单行 NDJSON 事件（`text`、`reasoning`、`tool_use`、`step_start`、`step_finish`、`error`）；
  - `readExport(document: dict) -> None`：接收权威导出并核对已导入历史；反序列化按导出顺序核对已观测 part，后段缺失或变化时先保留已核验前缀再报错；
  - `mergePart(message: dict, part: dict) -> None`：将单个 OpenCode `part` 合并进会话消息，已消费的 part 必须与原值深相等；
  - `jsonEqual(left, right) -> bool`（类方法）：严格 JSON 结构深相等比较（区分 `bool` 与 `int`）。
- **为什么这样设计**：与无状态的 `NativeContext` 相对，`OpenCodeContext` 是一个带去重与一致性检查的长生命周期容器。两套截然不同的实现共用同一个 `HarnessSerializer.deserialize(source) -> list[TurnContext]` 签名而无需妥协，验证了扩展契约本身的适用性。
