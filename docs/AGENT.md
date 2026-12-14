# Agent 执行包：Agent、Harness 与 Execution

本文与[类模型](mmds/agent-class-model.mmd)定义本轮目标契约。[设计哲学](PHILOSOPHY.md)说明设计依据，[使用指南](guide/README.md)面向调用方。与开发快照的差异见[迭代交接](INSIGHTS.md)，旧接口对照见 [v0.2.1 历史契约](AGENT-v0.2.1.md)。

## 1. 目标和边界

使用者提交任务、观察成果、延续会话；配置维护者选择产品、资源和权限；扩展者接入成套产品或 CLI 服务。AgentRig 只实现通用执行。业务进度、编排和验收由下游负责。模型声称完成、子进程退出、会话成功和业务验收是不同事实。

```mermaid
flowchart LR
    User[调用方] --> Agent
    User --> AgentContext
    Agent --> Harness
    Harness --> Execution
    Agent --> Execution
    Agent --> AgentResult
    Agent -->|构造并持有| CliTool
    AgentConfigBuilder --> CliToolConfigBuilder
    CliTool -->|共享 cfg| AgentConfig
    Harness --> AgentResult
    Harness --> HarnessSerializer
    HarnessSerializer --> AgentContext
    HarnessSerializer --> HarnessContext
    AgentConfigBuilder --> HarnessFactory
    HarnessFactory --> Harness
```

## 2. 依赖与 API 设计哲学

运行依赖 `agentrig → harness → exec`。应用从根包导入；扩展从 `agentrig.harness` 导入，系统命令设施从 `agentrig.exec` 导入。配置、上下文和结果归 `utils`。Agent 不解释具体产品的原生协议，Execution 不猜测产品所需路径，不读取下游状态。标准库以外没有第三方运行依赖。

### 2.1 生命周期与所有权

`Agent(builder)` 只接收 `AgentConfigBuilder`。构造时取得一次运行配置、配套 Harness 和常驻 `exe`，按 `builder.clits` 的声明创建本 Agent 独占的工具实例。构造失败按依赖顺序回滚。支持 `with`；`close()` 在运行中拒绝，依次关闭服务、Harness、Execution 与自有资源，完成后幂等，失败保留可重试句柄，关闭过程中不可开始新工作。用户的工作区、上下文、工具的外部业务依赖和已交付记录不随 Agent 消亡。`copyWorkspace(destination)` 只导出自有工作区，拒绝相互包含的目录。

`AgentContext()` 由调用方创建。对话和工作环境独立：同一 Agent 可用新上下文开始另一会话，复用上下文可延续历史。所有 Harness 都直接读写传入的上下文。框架不为每轮备份历史，也不在失败时回滚会话。需要保留起点时，调用方在运行前用 `ctx.fork()` 分支或 `ctx.save()` 保存。

同一 Agent 和同一上下文均拒绝重入；后台启动前完成占用和取消信号复位。运行中通过结果观察，不并发编辑或保存同一上下文。`cancel()` 只请求取消当前活动，不等于已经结束。

### 2.2 生产调用路径

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer

ctx = AgentContext()
with Agent(AgentConfigBuilder.default()) as agent:
    result = agent.arun(ctx, '检查工作区中的测试')
    for turn in result.getTurnsIter():
        if isinstance(turn, Answer):
            print(turn.content)
    print(result.status.name)
```

调用方选择是否等待，记录如何读取与执行入口无关。`run(context, prompt)` 阻塞到收尾；`arun(context, prompt)` 是普通方法，立即返回后台继续更新的同一轮 `AgentResult`，无需 `await`。接受 `Prompt`、字符串、`(content, files)` 或 `(content, files, skills)`。移除 `stream`、`astream`；退出迭代不会自动取消。退出 `with` 前应等待本轮收尾。

## 3. 结果与协作契约

### 3.1 记录和观察

`AgentResult` 只有五个公开字段。它不持有工作线程、执行句柄或读者游标。生产者独立推进，不依赖用户消费。列表由生产者追加，观察者只读；每个迭代器从头独立计数，以条件通知等待数据，不忙轮询，不持锁跨越 yield。发布记录后再通知，防止错过先于等待到达的数据。

| 字段 | 含义与读取方式 |
| --- | --- |
| `status` | 本轮状态。必要收尾结束、运行占用释放后发布主终态。清理失败时上下文仍可复用，原 Agent 只允许重试关闭。 |
| `turns` | 本轮保留在主上下文中的同一批对象。首条有效输出到达时先交付 `Prompt`，再交付输出；没有输出时列表为空。`getTurnsIter()` 在收尾后读完剩余记录即结束。后续运行不扩展旧列表，编辑共享对象仍可见。 |
| `subagent_ctxs` | 本轮取得的所有层级子上下文，以产品 session ID 扁平索引。先登记再发布子会话事件。`getTurnsIter(session_id)` 读取对应上下文的记录；不把子记录加入父历史。 |
| `clits` | 已启动工具名称到本轮 `CliToolResult` 的字典。`getClitsIter(clits_name)` 读取接受的 JSON 值（包括 null），不重复验证或复制。 |
| `events` | 追加式 `list[tuple[Status, str 或 None]]`，主会话用 `None`，子会话用对应键。`getEventIter()` 从第一项观察，读到末尾等待，终态也不自动退出。调用方显式 break，有限回看直接遍历 `events`。 |

主记录和 CLI 读者须能在失败、零输出、取消及部分启动时结束等待。已配置但尚未启动的工具与未知名称应区分；未知名称抛 `KeyError`。事件历史只保留状态与来源，不复刻 turn。协调字段只负责唤醒、判定收尾边界及识别待启动工具，不保存平行结果副本。

### 3.1A 统一执行状态

使用 `Status`（IntEnum），显式判断枚举而非真值。`base()` 返回所属母类型，无上级时返回自身。各对象只使用各自合法的状态。具体原因必须能可靠判定，不猜测细分类别。

| 值 | 含义 |
| --- | --- |
| `SUCCEEDED = 0` | 达成相应协议完成条件 |
| `PENDING = 6`、`RUNNING = 7` | 待启动、运行中 |
| `UPDATED = 8` | 仅用于更新通知，不赋给记录状态 |
| `FAILED = 100` | 失败（100 段） |
| `FAILED_CLEANUP = 101` | 仅 `CliToolResult` 使用：服务本身未失败，但清理失败。`base()` 返回 `FAILED`。 |
| `CANCELLED = 200` | 被取消（200 段） |
| `TIMEOUT = 300` | 明确超时（300 段） |
| `UNSUPPORTED = 400` | 能力或表达不支持（400 段） |
| `REJECTED = 500` | 权限拒绝（500 段） |

`RUNNING`、`UPDATED`、终态按实际发生发布；前置失败可直接终止。成功要求本轮协议和必要收尾均成功。一次工具失败经模型恢复后会话仍可成功。`HarnessState` 只表示执行设施状态。主结果不拼接 `text`、不保存 `error` 文案或 `complete`、`started`、`context_id`、`added_turn_ids`、`artifacts`；工具和命令自己的诊断不因此删除。

### 3.2 Harness 通信契约

主会话只有一个写入目标，即调用方传入的 `AgentContext`。每条记录只追加一次：

1. **准备输入。** `Agent` 取得占用并校验上下文、Prompt 与 ID。受理前拒绝不写历史。受理后在独占的原会话末尾临时放入本轮 `Prompt`，供产品投影和压缩边界引用。此时 `result.turns` 仍为空。
2. **投影与写回。** `Harness.run` 检查调用参数和设施状态，通过 `serialize` 得到产品上下文。`_run(execution, actx, hctx, result, on_turn=None)` 同时接收原会话和产品投影。具体 Harness 装配产品默认指导、工具与技能，核验并选取本轮新增片段，交给 `deserialize(actx, fragment)` 直接合入原会话。不得回写导入的历史或重复追加本轮输入。
3. **交付首条输出。** 产品按写入顺序将已合入的 turn 引用交给 `on_turn`。第一条有效主会话输出使本轮 Prompt 留在历史中。Agent 将同一个 Prompt 和首条输出依次加入 `result.turns` 后再通知读者，随后只交付新增引用。推理、完整工具交互、压缩等均算输出，不要求已有 `Answer`。独立子会话、CLI 提交和状态事件不计作主会话 turn。
4. **结束本轮。** 没有主会话输出时，Agent 在释放占用前移除本轮临时 Prompt，原历史不变。已有输出时，即使后段损坏、失败或取消，也保留输入和已核验的前缀。`_run` 返回产品 `Status`，`Harness.run` 核验终态；Agent 回收工具并释放占用后发布主终态。持久化仍由调用方显式发起。

`serialize(context, workspace)` 只读输入。`deserialize(actx, hctx) -> tuple[PersistContext | None, list[TurnContext] | None]` 合入给定片段，返回本次提供的常驻内容与新增 turn 引用，缺项为 `None`。没有 persist 不改变原值；提供基础提示词时整体替换，追加指导和声明按序合入，技能按名合入。独立导入完整会话时用空目标。两个方向都不注入默认值，不记消费游标，不对重复提交做历史去重。

**校验边界。** Agent 在运行入口检查调用方的上下文。直接使用 Serializer 时由调用方保证已有上下文合法，需要时可显式调用 `ctx.validate()`。Serializer 负责产品表达能力、新片段自身及其与目标的衔接，不重复校验旧历史。导入时核对片段携带的 ID 是否冲突、消息顺序和压缩引用是否有效。Native 的普通模型回执不携带公共 turn ID，按新增记录生成身份，无需为每条回执重建历史 ID 集合。

`tokenUsage` 使用相同的输入投影，不追加记录。合法输入无法投影到该产品或无法准确计量时返回 `None`；输入本身非法仍报错。

### 3.2.1 静态配置管理和模型取得

`AgentConfigBuilder` 统一提供 `env`、`harness`、`provider` 和 `clits`。前三项配置运行环境、产品和模型；`clits` 是仅在进程内使用的 CLI 工具装配声明。`build()` 冻结目录值、固定 provider 与 model，并将内存蓝图快照放入 `cfg.builder`。它不构造工具，也不在 `AgentConfig` 上另设 `clits`。详见[构建器](guide/reference/01-builders.md)与[配置值](guide/reference/02-config-values.md)。

**内存复制保留声明。** 从 Builder、`AgentConfig` 或 `cfg.builder` 派生时，工具表和各项参数容器独立，工具类型与每个业务参数保留原引用。修改派生蓝图的声明不会改变源蓝图或已构造的工具。队列等业务对象仍由下游管理。

**文件存取忽略 `clits`。** `save(path)` 和 `writeHomeConfig()` 不读取、校验或序列化工具声明，也不清空原有声明。新建、`load(path)`、`readHomeConfig()` 和 `default()` 得到的 Builder 均从空 `clits` 开始。即使业务参数全是 JSON 值也不例外。配置文件不负责发现或导入下游 Python 类型。

`EnvConfigBuilder.home()` 统一管理进程级 HOME、HOME_CONTEXTS、HOME_CACHE；独立蓝图文件不包含这些类常量。`AgentConfigBuilder.default()` 先导入产品本机默认，再应用全局文件。Provider 头与凭据不输出到日志。严格 JSON，只有明确支持的产品配置入口允许 JSONC。

工厂按 `agentrig.harness.__all__` 与唯一 `name` 解析。校验模型、effort、配置、权限与安装；无法落实的要求明确拒绝。Factory 不进入运行配置。运行态只通过同一 `cfg` 取得配置和资源。构建时仅 sandbox 执行路径发现，`owned=True` 仅用于本实例在 cache 内独占创建、回收的精确可写目录。host 不提供隔离。

### 3.2.2 CliTool 工具通道与结构化反馈契约

**声明工具。** `builder.clits.add(tool_type, *args, **kwargs)` 只接受具体 `CliTool` 子类，按 `tool_type.name` 拒绝重名。`add`、`remove(name)`、`clear()` 返回根 Builder，`tools()` 按名称返回装配声明。声明不启动服务，不授予命令权限，也不写入 `PersistContext.tools`。

**构造工具。** 有声明时，`Agent(builder)` 先核验产品命令权限，准备本实例的 IPC 环境。取得 `cfg` 后按登记顺序调用 `tool_type(cfg, *args, **kwargs)`，每个类型只构造一次。基类先建立 `self.cfg` 和服务字段，再调用 `self.hookInit(*args, **kwargs)`，最后校验 `schema()`。子类通过 `hookInit` 接收业务参数，不必接收框架配置；钩子和校验器均可使用 `self.cfg`。初始化或校验失败使 Agent 构造失败，回滚本次取得的资源。

**实例与轮次分开。** 同一蓝图构造多个 Agent 时，各自创建工具实例并引用各自的 `AgentConfig`。同一 Agent 跨轮复用实例和业务状态，按轮起停服务。下游可显式传入同一队列等对象供不同实例协作。

**连接按 Agent 隔离。** 配有工具的 Agent 在 `HOME_CACHE/clits/` 下创建独占短目录（`0700`），通过本实例的 `AGENTRIG_TOOL_SOCKET_DIR` 定位 `<工具名>.sock`。沙箱只为本实例开放该子目录的写权限。完整路径超过平台限制时明确报错。服务回收后才能删除目录。

**临时技能只服务于本次投影。** Agent 在独占上下文时为执行与计量提供相同的 `agentrig-cli-tools` 技能。同名冲突在受理前拒绝。只临时登记这一项，在释放占用前移除，失败或取消也要清除。保留调用方的其他常驻内容，不复制历史、不改写原蓝图。

**记录按轮交付。** `start(socket_path)` 创建并返回本轮记录，登记到 `result.clits[name]`；`fetch(result)`、服务线程与 `stop()` 使用同一对象。新的 start 不改旧记录。服务只把校验并接受的提交追加到 answers，拒收保留在 errors。`stop(cancel=True)` 立即发信号，正常 stop 等待在途回调并回收；清理失败可重试，不能提前宣称资源已释放。详见[工具与校验协议](guide/06-clitool.md)。

**服务故障与清理重试。** `CliTool` 负责启动回滚和资源回收。只有 `FAILED_CLEANUP` 可在清理重试成功后恢复为 `SUCCEEDED` 或 `CANCELLED`。服务故障即使同时遇到清理失败，也保持 `FAILED`；关闭后保留故障与业务拒收诊断。已回收的服务故障不阻止关闭。主会话的失败终态不随工具清理重试改变。

## 4. 上下文

`PersistContext.merge(source)` 负责将已译出的常驻片段按上节规则合入，避免各产品重复定义字段语义。`Agent._start` 统一两种运行入口的占用、交付和释放。`AgentResult._publish` 在条件锁下追加通知并唤醒观察者。CLI 答案使用本轮 `CliToolResult` 的独立条件通知。

`AgentContext` 独立持有 `id`、`revision`、`lock`、`persist`、`turns`。保存单文件原子替换，检查版本冲突；默认目录为 HOME_CONTEXTS。`fork` 和复制取得新身份、独立锁和深拷贝内容。`PersistContext` 默认独立空值。四个直接字段与交互类型详见[上下文手册](guide/reference/04-context-turns.md)。不从路径外观猜测类型；只读取显式提供的文件，按 workspace 解释相对路径。产品默认注入不得覆盖显式要求，不能从历史导出臆造当时的模型输入。

`Json.validate(value)` 校验内存中的 JSON 值，不修改或复制输入。`Json.copy(value)` 按相同规则生成独立值，将嵌套 `Mapping` 规范化为字典。`ToolDesc.parameters` 与 `CustomToolDesc.custom` 在构造和导出时用 `Json.copy` 隔离外部数据；声明本身仍可编辑。工具记录和 CLI 回调也使用 `Json` 的通用规则，各对象负责自己的字段语义。观察已交付记录不触发复制。

`SubagentToolCall` 记录父会话收到的完整工具交互，保留 `agent_type`、`description`、`prompt`、`output`、可选 `session_id` 和调用身份、状态、错误。无 `context` 字段。父会话保存、加载、重放不需子历史。子会话可在工具闭环前单独登记；不可取得时不造记录。`session_id` 对应产品原生会话（OpenCode `metadata.sessionId`），不同于 `call_id` 和 `AgentContext.id`。从历史取得 ID 并不保证还能续调或获得原有权限。

## 5. 命令、取消与资源边界

`Execution` 常驻但不另存配置副本；每条命令按 `cfg.env` 读取工作区、路径和动态环境并叠加本次覆盖。sandbox 仅原路径白名单，不隐式授权整个 HOME 或 cache，不可用时明确失败。`Agent` 无总超时、无预算门禁和默认重试；单命令可有正有限 timeout。取消置位并终止进程组，关闭等待在途操作结束。仅明确的有界收尾命令可用 `cleanup=True`，不能清除已有取消信号，新取消或关闭可打断收尾。实现按独立短锁维护取消代数，不在锁内启动、终止或等待进程。见[执行与隔离](guide/03-isolation.md)。

## 6. 产品边界

### 6.1 OpenCode

`import → run --format json --thinking --auto → export`。默认导入转换 `ask` 为 `allow`，保留明确拒绝并禁用 question，直接传入 `ask` 时校验拒绝。无产品导入或权限配置时默认拒绝。保持权限规则顺序及会话拒绝边界。运行临时文件仅在本轮 cache 内生成，退出清理。环境与工厂契约见[产品手册](guide/reference/05-harness-contracts.md)。

NDJSON 是观测证据，不足以区分摘要与回答。核验 export 的会话、导入前缀、父子消息链接、观测 part 和真实完成态后再交付。末条必须为无错误普通 assistant 且 `finish=stop`。取消后可有界导出已完成前缀，取消不会因收尾成功变为成功。坏协议判失败，良构但不能无损表达的结构判不支持；运行失败优先。子会话仅凭可验证的产品证据索引，不保证实时可见。

`Compaction` 以完成的摘要及其父标记定位替换前缀；映射到公共 turn 边界，保留可恢复的尾部与可选自动续跑提示。摘要不计作普通回答，合成续跑不计作用户输入。投影先确定有效历史，再解析附件与技能；不重新生成旧摘要，不重发失效材料。连续压缩不得复活历史；不能映射消息分组、溢出重投、未知内部消息、已裁剪工具结果等明确拒绝。禁用产品 prune，不禁用自动压缩。

### 6.2 Native

通过 `Execution` 运行独立 `python -I` 传输进程，凭据和附加头走 stdin。使用 OpenAI-compatible 非流式请求，逐次处理响应、工具请求和反馈；只运行明确授权的 `run_command`。支持推理字段差异，协议错误、截断与明确拒答不算成功。最后必须有有效回答。不能重放的压缩、工具或产品声明明确拒绝。
