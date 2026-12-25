# Agent 执行包：Agent、Harness 与 Execution

本文与[类模型](mmds/agent-class-model.mmd)定义本轮目标契约。[设计哲学](PHILOSOPHY.md)说明设计依据，[使用指南](guide/README.md)面向调用方。

## 1. 目标和边界

使用者提交任务、观察成果、延续会话；配置维护者选择产品、资源和权限；扩展者接入成套产品或 CLI 服务。AgentRig 只实现通用执行。业务进度、编排和验收由下游负责。模型声称完成、子进程退出、会话成功和业务验收是不同事实。

```mermaid
flowchart LR
    User[调用方] --> Agent
    User --> AgentContext
    User -->|观察与等待| AgentResult
    Agent --> Harness
    Harness --> Execution
    Agent --> Execution
    Agent -->|创建与发布主终态| AgentResult
    Agent -->|构造并持有| CliTool
    AgentConfigBuilder --> CliToolConfigBuilder
    CliTool -->|共享 cfg| AgentConfig
    Harness -->|交付主子会话记录| AgentResult
    Harness --> HarnessSerializer
    HarnessSerializer --> AgentContext
    HarnessSerializer --> HarnessContext
    AgentConfigBuilder --> HarnessFactory
    HarnessFactory --> Harness
```

## 2. 依赖与 API 设计哲学

运行依赖 `agentrig → harness → exec`。应用从根包导入；扩展从 `agentrig.harness` 导入，系统命令设施从 `agentrig.exec` 导入。配置、上下文和结果归 `utils`。Agent 不解释具体产品的原生协议，Execution 不猜测产品所需路径，不读取下游状态。标准库以外没有第三方运行依赖。

### 2.1 生命周期与所有权

`AgentConfig` 是运行期唯一的**配置与运行时场地服务提供方**，只承担“配置”职能：四个子配置（`EnvConfig`、`HarnessConfig`、`ProviderConfig`、`CliToolConfig`）在 `AgentConfigBuilder.build()` 事务中收口完成路径长度计算、客户端环境注入、沙箱白名单合并、专属缓存目录与工作区物化及静态兼容性校验并冻结。`Harness`、`Execution`、`CliTool` 三者本体同构，均单向消费 `cfg` 提供的配置与场地服务，避免 `Config ↔ 活执行组件` 循环引用；`Harness` 独占序列化器副本。`AgentContext` 复制传入的常驻背景，`PersistContext` 在构造和合并时复制工具声明。`AgentContext` 接管交互记录，`AgentEvent` 和 `AgentResult.getTurns()` 引用原记录。`fork()` 为新会话深拷贝历史。

因运行时配置准备已下沉至 `AgentConfig` 体系内部，`Agent` 在构造、独占持有并跨轮调度 `harness`、`exe`、`clits` 三套活体执行设施的同时，保持纯粹轻量的调度 Facade。`Agent(builder)` 只接收 `AgentConfigBuilder`：构造时通过 `self.cfg = builder.build()` 一步取得运行配置（含由 `CliToolConfigBuilder.build()` 独占创建的 `0700` Socket 目录），拉起配套 `Harness`、常驻 `exe` 及本 Agent 独占的工具实例。构造失败按依赖顺序回滚。支持 `with`；`close()` 在运行中拒绝，先停止工具服务，再依次关闭 Harness、Execution 与 `cfg`（由 `cfg.close()` 先经 `clits.close()` 以 `rmdir` 回收空 Socket 目录、非空保留重试，再经 `env.close()` 回收环境资源），完成后幂等，失败保留可重试句柄，关闭过程中不可开始新工作。单独调用 `builder.build()` 的调用方同样拥有返回的 `AgentConfig` 并须调用 `close()` 回收 Socket 目录与临时工作区。用户的工作区、上下文、工具的外部业务依赖和已交付记录不随 Agent 消亡。调用方通过 `agent.cfg.env.copyWorkspace(destination)` 导出自有工作区，拒绝相互包含的目录。

`AgentContext()` 由调用方创建。对话和工作环境独立：同一 Agent 可用新上下文开始另一会话，复用上下文可延续历史。Harness 基类把新增记录直接合入原会话。需要保留起点时，调用方在运行前用 `ctx.fork()` 分支或 `ctx.save()` 保存。

同一 Agent 和同一上下文均拒绝重入；后台启动前完成占用和取消信号复位。运行中通过结果观察，不并发编辑或保存同一上下文。`agent.cancel()` 只请求取消调用时的当前活动，不等于已经结束。应用若允许按任务取消，应串行处理启动与停止请求，按自己的任务编号丢弃过期请求。`AgentResult` 供观察和等待，不作为取消句柄。

### 2.2 生产调用路径

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext

ctx = AgentContext()
with Agent(AgentConfigBuilder.default()) as agent:
    result = agent.arun(ctx, '解释测试中共享数据库连接的风险')
    # 调用方可以同时处理其他工作
    result.join()
    print(result.status.name)
```

`arun(context, prompt)` 是唯一启动入口，启动工作线程后直接返回本轮 `AgentResult`，无需 `await`。`run(context, prompt)` 调用 `arun`，再调用这份结果的 `join()`。两者接受 `Prompt`、字符串或有序的 `list[str | Path | set[str]]`。技能集合在原位按名称稳定展开。`Prompt` 将路径转换为 `File`，也可直接接收列表中的 `File`。旧元组及分列式 Prompt 存档不再接受。

`File` 立即按当前目录解析绝对路径并检查普通文件，`FileType` 按后缀初判。文件由调用方保管，存档只记绝对路径。加载重新检查路径，发送时读取有效历史中的当前内容。`File` 自身负责通用文件读取、实际格式与结构完整性核验（PNG、JPEG、WebP、PDF 与 UTF-8 文本，拒绝非法控制字符及保留媒体 Data URL 头）以及不缓存字节的 `read()`、`toBase64()`、`toDataUrl()` 编码；`HarnessSerializer` 直接消费 `File` 做产品协议映射，仅在外部 CLI `-f`、沙箱路径核对与存档等系统路径边界使用 `file.path`。工具读到的图片和 PDF 归原 `ReadToolCall`，不能借模型给出的路径绕过读取权限。文件缺失在构造时抛出文件系统异常，受理后读取失败为 `FAILED`。

Native 按序发送文字、图片和 PDF；OpenCode 当前轮支持前置附件和后续文字。无法保序或保证透传时返回 `UNSUPPORTED`，明确拒绝图片或 PDF 时分别为 `UNSUPPORTED_IMAGE`、`UNSUPPORTED_PDF`，两者 `base()` 均为 `UNSUPPORTED`。不得以路径或占位文本冒充已发送的附件。

同步 `run()` 等待时若被 Ctrl+C 中断，只请求取消自己启动且尚未结束的那一轮，等它收尾后向调用方重抛 `KeyboardInterrupt`。单独中断 `join()` 或退出迭代只影响当前观察者。退出 `with` 前须等本轮结束。

## 3. 结果与协作契约

### 3.1 记录和观察

`AgentResult.join() -> AgentResult` 等到本轮发布主终态，返回自身。可以重复等待，也可以多人同时等待；已结束时立即返回。它与读者共用本轮的条件通知，不消费记录，不持有工作线程或执行句柄。

从根包导入 `AgentEvent`。`AgentEvent(status, turn=None, session_id=None)` 是不可变的事件记录。`status` 为 `Status`，仅 `UPDATED` 必须且只能引用一条已写入的 `TurnContext`；纯状态事件的 `turn` 为 `None`。主会话的 `session_id` 为 `None`，子会话用非空产品 ID。事件固定的是交付时的关联，后续编辑同一条记录仍可见。

`timestamp` 是事件创建时自动取得的 UTC `datetime`，带时区，不作为构造参数。它记录 AgentRig 交付事件的时刻。回放按 `events` 的顺序，时间相同也不重排。OpenCode 批量导出时不能据此推算工具的实际执行时间。

`AgentResult` 只维护以下四个公开字段。生产者不依赖读者推进。`_publish` 在记录可见后追加事件并唤醒等待者。

| 字段 | 含义与读取方式 |
| --- | --- |
| `status` | 本轮状态。必要收尾结束、运行占用释放后发布主终态。清理失败时上下文仍可复用，原 Agent 只允许重试关闭。 |
| `subagent_ctxs` | 各层子会话按产品 session ID 扁平索引，保留独立历史和常驻内容，子记录不进入父历史。 |
| `clits` | 已启动工具名称到本轮 `CliToolResult` 的字典。`getClitsIter(clits_name)` 读取接受的 JSON 值（包括 null），不重复验证或复制。 |
| `events` | 按交付顺序追加的 `list[AgentEvent]`，是本轮逐条交付的唯一记录。观察者只读。 |

`getTurns(session_id=None)` 按事件顺序筛选指定会话已交付的记录，默认主会话。每次立即返回新列表，元素仍是原对象；没有匹配项时返回空列表。后续追加不扩展已返回的列表，后续轮次不扩展旧结果。

`getEventIter()` 从第一项开始，每位读者独立计数，追上进度后按条件等待，不持锁跨越 `yield`。主终态也是最后一条事件，交付后自然退出；子会话结束不影响读取。失败、零输出、取消和部分启动也须能结束等待。CLI 工具仍区分尚未启动与未知名称，未知名称抛 `KeyError`。

### 3.1A 统一执行状态

使用 `Status`（不可变 `int` 值对象），通过 `==` / `!=` 比较状态码而非 `is` 或真值。`Status.XXX("desc")` 可返回携带单行诊断说明 `desc` 的新 `Status` 实例（规范常量自身的 `desc` 为 `None`），与对应规范常量 `==` 相等且哈希相同。`base()` 返回所属母类型（规范常量，`desc` 为 `None`），无上级时返回对应规范常量。各对象只使用各自合法的状态。具体原因必须能可靠判定，不猜测细分类别。

| 值 | 含义 |
| --- | --- |
| `SUCCEEDED = 0` | 达成相应协议完成条件 |
| `PENDING = 6`、`RUNNING = 7` | 待启动、运行中 |
| `UPDATED = 8` | 仅用于更新通知，不赋给记录状态 |
| `FAILED = 100` | 失败（100 段） |
| `FAILED_CLEANUP = 101` | 仅 `CliToolResult` 使用：服务本身未失败，但清理失败。`base()` 返回 `FAILED`。 |
| `FAILED_EARLY_EXIT = 102` | 工作线程收到 `SystemExit()`、`SystemExit(None)` 或 `SystemExit(0)`，但没有正常交回执行结果 |
| `FAILED_USAGE = 103` | 已确认是参数用法错误，例如 `argparse` 因参数非法退出（通常为 2） |
| `FAILED_CONTEXT_VERIFY = 105` | 流式或导出上下文校验失败（例如 `export` 失败、与已观测流式片段矛盾或无法通过结构核验）；已交付记录保留。`base()` 返回 `FAILED`。 |
| `CANCELLED = 200` | 被取消（200 段） |
| `CANCELLED_INTERRUPT = 201` | 工作线程收到 `KeyboardInterrupt`，或产品确认因中断退出（常见约定为 130） |
| `TIMEOUT = 300` | 明确超时（300 段） |
| `UNSUPPORTED = 400` | 能力或表达不支持（400 段） |
| `REJECTED = 500` | 权限拒绝（500 段） |

`RUNNING`、`UPDATED`、终态按实际发生发布；前置失败可直接终止。成功要求本轮协议和必要收尾均成功。一次工具失败经模型恢复后会话仍可成功。`HarnessState` 只表示设施生命周期。

**退出原因由知道它的一方解释。** 产品按自身协议把已确认的原因转成 `Status`。工作线程中未被产品处理的 `SystemExit` 由 Agent 在收尾时归类：无参、`None` 或整数 0 表示提前退出，其余原因不明的值（包括 1、字符串）归 `FAILED`。不跨线程重抛。不能仅凭数字 2 或 130 猜原因，也不能把退出码强转成 `Status`。外部命令的原始退出码仍归 `ExecutionResult.returncode`。

主会话的终态为 `SUCCEEDED`、`FAILED`、`CANCELLED`、`TIMEOUT`、`UNSUPPORTED`、`REJECTED`，以及仅用于会话的 `FAILED_EARLY_EXIT`、`FAILED_USAGE`、`FAILED_CONTEXT_OVERFLOW`、`FAILED_CONTEXT_VERIFY`、`CANCELLED_INTERRUPT`。子代理单次调用的终态取自 `SubagentToolCall.status`，限于前六项。按大类处理用 `result.status.base()`；不能确定细分时直接使用相应大类。

### 3.2 Harness 通信契约

`Agent.arun` 独占 Agent 和原会话，校验上下文、Prompt 与 ID。受理前拒绝不写历史；受理后暂存本轮 `Prompt`，供投影和压缩引用。此时 `result.getTurns()` 为空。

工作线程调用 `self.harness(self.exe, context, result)`。基类 `Harness.__call__(execution, actx, result)` 检查参数和设施状态，独占设施，通过 `serialize` 得到产品输入，再调用同一实例的 `run(execution, hctx, emit) -> Status`。产品装配默认指导、工具和技能，驱动原生协议。**运行中用 `emit` 报告新内容，返回时用 `Status` 说明主会话如何结束。**

`emit(fragment, *, session_id=None)` 是基类为本次调用提供的同步回调，只在 `run` 期间按顺序使用。`fragment` 必须是原生 `HarnessContext` 片段。只提交新增内容，不重复提交已导入的历史或本轮输入。

| 产品调用 | 框架交付 |
| --- | --- |
| `emit(fragment)` | 将主会话增量合入 `actx`，按写入顺序为每条新记录发布一个 `UPDATED`。 |
| `emit(fragment, session_id=child)` | 创建或复用独立子上下文。首次取得记录时先登记到 `subagent_ctxs`，再发 `RUNNING`，然后为每条新增记录发布带该 ID 的 `UPDATED`。 |

**写回与通知由基类一次完成。** 基类调用 `deserialize(target, fragment)`。即使译到一半抛错，也须先交付本次已经追加的记录，再处理错误；不能把尚未译完的片段报成成功。首次主输出到达时，在同一次交付中先为暂存的 `Prompt` 发布事件，再为每条输出发布事件。推理、完整工具交互和压缩都算主输出；子会话、CLI 提交和状态事件不算。

**结束的是一次调用。** `Harness` 从父会话本轮新增的 `SubagentToolCall` 读取 `call_id`、`session_id` 和 `status`。同一父会话中，同一次调用的回执只触发一次结束事件。子会话也可作为父会话。再次调用同一个子代理时，复用 `session_id` 对应的上下文，再发 `RUNNING`。连续提交同一次调用的片段只追加 `UPDATED`。没有回执时不根据子代理的回答猜测调用结果。

**父回执和子记录可能先后到达。** 子记录先到时，收到父回执就发布相应的子调用终态。父回执先到时，先交付这条父记录，等子会话下一批记录交付后再按回执顺序报告各次调用。再次调用也遵守这个顺序。只有一份合并导出时，子记录只交付一次，不猜哪些记录属于哪次调用。已交付过记录的子会话若在 `run` 退出时还有待报告的回执，此时交付这些调用结果。回执表示父代理收到的执行结果，不保证导出的子历史完整。

子会话先交付的常驻内容保留在本轮的子上下文里，直到首条记录到达才将该上下文登记到 `subagent_ctxs` 并通知读者。缺少子 ID 或始终取不到子记录时，仅保留父回执，不虚构子上下文或子事件。

**收尾归 Agent。** 基类核验产品返回的会话终态，非法返回或产品未处理的普通异常按 `FAILED` 处理，退出时释放本次占用。Agent 回收工具；没有主输出就移除暂存的 Prompt，否则即使失败或取消也保留输入及已写入的记录。释放运行占用后，Agent 发布主终态，唤醒 `join()` 的等待者。

`serialize(context, workspace)` 只读输入。`deserialize(actx, hctx) -> tuple[PersistContext | None, list[TurnContext] | None]` 合入给定片段，返回本次提供的常驻内容与新增 turn 引用，缺项为 `None`。没有 persist 不改变原值；提供基础提示词时整体替换，追加指导和声明按序合入，技能按名合入。独立导入完整会话时用空目标。两个方向都不注入默认值，不记消费游标，不对重复提交做历史去重。

**校验边界。** Agent 在运行入口检查调用方的上下文。直接使用 Serializer 时由调用方保证已有上下文合法，需要时可显式调用 `ctx.validate()`。Serializer 负责产品表达能力、新片段自身及其与目标的衔接，不重复校验旧历史。导入时核对片段携带的 ID 是否冲突、消息顺序和压缩引用是否有效。Native 的普通模型回执不携带公共 turn ID，按新增记录生成身份，无需为每条回执重建历史 ID 集合。

`Harness.__call__` 在本轮执行结束后将 `HarnessContext.token_usage` 中已观测到的非负整数自动回填到 `AgentResult.token_usage`（未观测到或无法准确计量时保持 `None`；调用方可自行结合 `ModelSpec.context_window` 计算占用比例）。

### 3.2.1 静态配置管理和模型取得

`harness.name(value=_UNSET, *, default=False)` 无参时读取名称。设置时先由 `resolveFactory` 确认工厂唯一且已导出；未知、重名、未导出或显式传入 `None` 均在改动配置前报错。仅切换名称时清空旧选项。`harness.default(target=None)` 沿用当前名称或使用指定目标，转调 `name(..., default=True)`。

`name` 调用 `HarnessFactory.setCfgBuilderOptions(cfg_builder, default)`。工厂直接配置原 `AgentConfigBuilder`，补齐非交互选项；`default=True` 时还导入本机配置。工厂负责先读取、校验再写入，不得修改环境和 CLI 声明。Builder 不保证第三方工厂抛错后自动回滚。

`harness.options(mapping)` 先校验整份输入，再按顶层键更新，不调用工厂。未提供的键保留，同名值整体替换，不递归合并。`options({})` 不改变配置。复制、保存、加载和构建使用相同的有效选项。

`AgentConfigBuilder` 统一提供 `env`、`harness`、`provider` 和 `clits` 四个子构建器。前三项配置运行环境、产品和模型；`clits` 是仅在进程内使用的 CLI 工具装配声明，提供局部 `validate()` 与无参 `build() -> CliToolConfig`（有工具声明时创建独占 `0700` Socket 目录，但不实例化活工具）。`CliToolConfig` 位于 `agentrig.utils`（不从根包导出），挂载于 `AgentConfig.clits`，与 `EnvConfig` 同构持有 `(tools, socket_dir, env_vals, paths)` 并在 `close()` 时以 `rmdir` 回收空 Socket 目录。`AgentConfigBuilder.build()` 冻结目录值、固定 provider 与 model、合并 `CliToolConfig` 的环境增量与路径授权，并将内存蓝图快照放入 `cfg.builder`；交付后 `Agent` 不再改写 `cfg.env`。详见[构建器](guide/reference/01-builders.md)与[配置值](guide/reference/02-config-values.md)。

**内存复制保留声明。** 从 Builder、`AgentConfig` 或 `cfg.builder` 派生时，工具表和各项参数容器独立，工具类型与每个业务参数保留原引用。修改派生蓝图的声明不会改变源蓝图或已构造的工具。队列等业务对象仍由下游管理。

**文件存取忽略 `clits`。** `save(path)` 和 `writeHomeConfig()` 不读取、校验或序列化工具声明，也不清空原有声明。新建、`load(path)`、`readHomeConfig()` 和 `default()` 得到的 Builder 均从空 `clits` 开始。即使业务参数全是 JSON 值也不例外。配置文件不负责发现或导入下游 Python 类型。

`EnvConfigBuilder.home()` 统一管理进程级 HOME、HOME_CONTEXTS、HOME_CACHE；独立蓝图文件不包含这些类常量。`AgentConfigBuilder.default()` 先导入产品本机默认，再应用全局文件。Provider 头与凭据不输出到日志。严格 JSON，只有明确支持的产品配置入口允许 JSONC。

工厂按 `agentrig.harness.__all__` 与唯一 `name` 解析。`canCfgBuilderWorks(builder)` 在构建事务中检查模型、effort、配置、权限、网络和安装；无法落实的要求明确拒绝。`getHarness(config)` 读取已冻结配置创建运行对象。Factory 不进入运行配置。运行态只通过同一 `cfg` 取得配置和资源。构建时仅 sandbox 执行路径发现，`getOwnedPaths()` 仅声明本实例在 cache 内独占创建、回收的精确可写目录。host 不提供隔离。

### 3.2.2 CliTool 工具通道与结构化反馈契约

**声明工具。** `builder.clits.add(tool_type, *args, **kwargs)` 只接受具体 `CliTool` 子类，按 `tool_type.name` 拒绝重名。`add`、`remove(name)`、`clear()` 返回根 Builder，`tools()` 按名称返回装配声明。声明不启动服务，不授予命令权限，也不写入 `PersistContext.tools`。

**构造工具。** 有声明时，`CliToolConfigBuilder.validate()` 核验产品命令执行权限，无参 `CliToolConfigBuilder.build() -> CliToolConfig` 校核 `<socket_dir>/<name>.sock` 字节长度上限、生成客户端 `env_vals` 增量及沙箱所需的只读运行依赖与可写 Socket 子目录授权，并以 `exist_ok=False` 独占创建 `0700` 的 `socket_dir`（不构造活工具；创建失败直接报错，绝不接管或误删外部已有目录），交由 `CliToolConfig` 独占持有并由根构建器在 `build()` 事务中合入候选 `EnvConfig`、固定在 `cfg.clits`。`Agent(builder)` 取得 `cfg` 后，按登记顺序调用 `tool_type(cfg, *args, **kwargs)`，每个类型只构造一次。基类先建立 `self.cfg` 和服务字段，再调用 `self.hookInit(*args, **kwargs)`，最后校验 `schema()`。子类通过 `hookInit` 接收业务参数，不必接收框架配置；钩子和校验器均可使用 `self.cfg`。初始化或校验失败使 Agent 构造失败，逆序回滚本次取得的资源与 `self.cfg`。

**实例与轮次分开。** 同一蓝图构造多个 Agent 时，各自创建工具实例并引用各自的 `AgentConfig`。同一 Agent 跨轮复用实例和业务状态，按轮起停服务。下游可显式传入同一队列等对象供不同实例协作。

**连接按 Agent 隔离。** `CliToolConfigBuilder.build()` 为配有工具的构建在 `HOME_CACHE/clits/` 下独占创建 `0700` 短目录并写入本实例的 `AGENTRIG_TOOL_SOCKET_DIR`，完整路径超过平台限制时在构建期明确报错，沙箱只为本实例开放该子目录的写权限。客户端定位 `<工具名>.sock`；`CliToolConfig.close()`（经 `AgentConfig.close()` 委托）在停止工具服务后以 `rmdir` 回收该空目录（非空保留重试）。Socket 目录不进入 `EnvConfig.owned_paths`，`Agent` 不直接创建或删除该目录。

**临时技能只服务于本次执行投影。** Agent 在独占上下文时为执行提供 `agentrig-cli-tools` 技能。同名冲突在受理前拒绝。只临时登记执行所需技能，在释放占用前移除，失败或取消也要清除。保留调用方的其他常驻内容，不复制历史、不改写原蓝图。

**记录按轮交付。** `start(socket_path)` 创建并返回本轮记录，登记到 `result.clits[name]`；`fetch(result)`、服务线程与 `stop()` 使用同一对象。新的 start 不改旧记录。服务只把校验并接受的提交追加到 answers，拒收保留在 errors。`stop(cancel=True)` 立即发信号，正常 stop 等待在途回调并回收；清理失败可重试，不能提前宣称资源已释放。每轮在所有工具服务启动且取消监视线程就绪后，Agent 按工具登记顺序以嵌套环绕链调用 `hookOutRun(context, result, next_call) -> Status`（外层先进入、内层先退出，默认 `return next_call()`）。最内层 `invokeHarness()` 守住取消拦截、最多 `_MAX_ATTEMPTS = 8` 次尝试及续跑前 `context.validate()`；最终返回值非 `Status` 时归类为 `Status.FAILED`。`rollbackPrompt()` 仅在 `context.turns` 末尾仍是暂存的 `prompt` 且 `result.events` 中从未发布该 `prompt` 事件时执行删除。详见[工具与校验协议](guide/06-clitool.md)。

**服务故障与清理重试。** `CliTool` 负责启动回滚和资源回收。只有 `FAILED_CLEANUP` 可在清理重试成功后恢复为 `SUCCEEDED` 或 `CANCELLED`。服务故障即使同时遇到清理失败，也保持 `FAILED`；关闭后保留故障与业务拒收诊断。已回收的服务故障不阻止关闭。主会话的失败终态不随工具清理重试改变。

## 4. 上下文

`PersistContext.merge(source)` 负责将已译出的常驻片段按上节规则合入，避免各产品重复定义字段语义。

`AgentContext` 独立持有 `id`、`revision`、`lock`、`persist`、`turns`。保存单文件原子替换，检查版本冲突；默认目录为 HOME_CONTEXTS。`fork` 和复制取得新身份、独立锁和深拷贝内容。`PersistContext` 默认独立空值。四个直接字段与交互类型详见[上下文手册](guide/reference/04-context-turns.md)。不从路径外观猜测类型；只读取显式提供的文件，按 workspace 解释相对路径。产品默认注入不得覆盖显式要求，不能从历史导出臆造当时的模型输入。

`Json.validate(value)` 校验内存中的 JSON 值，不修改或复制输入。`Json.copy(value)` 按相同规则生成独立值，将嵌套 `Mapping` 规范化为字典。`ToolDesc.parameters` 与 `CustomToolDesc.custom` 在构造和导出时用 `Json.copy` 隔离外部数据；声明本身仍可编辑。工具记录和 CLI 回调也使用 `Json` 的通用规则，各对象负责自己的字段语义。观察已交付记录不触发复制。

`SubagentToolCall` 记录父会话收到的完整工具交互，保留 `agent_type`、`description`、`prompt`、`output` 和调用身份、状态、错误。无 `context` 字段。父会话保存、加载、重放不需子历史。子会话可在工具闭环前单独登记；不可取得时不造记录。

父会话分别保存请求和结果中的两个可选字符串。仅限关键字的 `requested_session_id` 记录请求明确指定的会话编号，默认 `None`。`session_id` 记录实际返回的会话编号，不同于 `call_id` 和 `AgentContext.id`。两者可不同，也可独立缺省。只有 `session_id` 用于查找子历史和发布子事件，缺失时不拿请求编号补齐。从历史取得 ID 并不保证还能续调或获得原有权限。

## 5. 命令、取消与资源边界

`AgentConfigBuilder.build()` 在同一构建事务中解析产品工厂、依次调用 `harness.build()`、`provider.build()`、`clits.build(mode=..., env_vals=..., home_cache=...)`、`env.build(extra_paths=..., owned_paths=..., extra_env=...)`。每个子构建器自行执行局部 `validate()`，不再越过根构建器访问兄弟构建器或 `HarnessFactory`。`sandbox` 模式下由根构建器查询 `factory.getRequiredPaths()` 与 `factory.getOwnedPaths()` 并与 `clits.paths` 一并交给 `env.build()` 统一校验、核验冲突与物化目录；`clits.env_vals` 也通过 `extra_env` 一次合并，消除事后二次合并。随后根构建器调用 `factory.canCfgBuilderWorks(self)` 并构造交付冻结的 `AgentConfig(harness=..., provider=..., env=..., builder=..., clits=...)`；交付后 `Agent` 不再改写 `cfg.env`。任何步骤失败时统一回滚已创建的候选 `env` 与 `clits`；只有根构建器返回才完成交付。单独调用根 `validate()` 预检四个子构建器与工厂兼容性，不分配目录。

单份蓝图由 `provider.provider()` 选定至多一家外部供应商，独立文件保存对象或 null。全局库保留列表，`writeHomeConfig()` 默认合并当前项，显式传 `providers` 才整体替换。`builder.provider.validate()` 只检查本地选择；`ProviderConfigBuilder.validate(spec, model=None)` 才会探测网关。

仅 `sandbox` 调用工厂的 `getRequiredPaths()` 取得已有路径与写权限、`getOwnedPaths()` 取得专属可写目录；POSIX 可执行文件的运行时只读依赖（如动态链接器、共享库、CA 证书与 DNS 配置）由 `Execution.buildCommand()` 在组装 `bwrap` 命令时内部自动挂载，不再通过 `HarnessFactory` 暴露，也不混入 `EnvConfig.paths`。`EnvConfigBuilder.build(*, extra_paths=(), owned_paths=(), extra_env=None)` 校验并分配产品专属目录、统一核验路径权限与归属冲突（禁止授权整个 `HOME_CACHE` 或 `HOME_CACHE/clits` 根目录，但允许 `extra_paths` 传入单个实例的 `socket_dir`），构造失败逆序回滚；`CliToolConfigBuilder.build(*, mode="host", env_vals=None, home_cache=None)` 独占创建工具 Socket 目录。`EnvConfig` 只管理生效环境、路径白名单、`workspace`／`owns_workspace` 与产品 `owned_paths`；`AgentConfig.close()` 先调用 `clits.close()` 以 `rmdir` 回收空 Socket 目录（非空保留重试），再调用 `env.close()` 逆序清理 `owned_paths` 和自有临时工作区。直接构建环境、工具配置或总配置的调用方负责关闭返回值。

`Execution` 常驻但不另存配置副本；每条命令按 `cfg.env` 读取工作区、路径和动态环境并叠加本次覆盖。`host` 与 `sandbox` 均从当前进程 `os.environ` 拷贝起步再叠加显式配置；`sandbox` 聚焦文件系统隔离，仅原路径白名单并自动只读挂载 `PATH` 中已存在的非禁目录，不隐式授权整个 HOME 或 cache，不可用时明确失败。`Agent` 无总超时、无预算门禁和默认重试；单命令可有正有限 timeout。取消置位并终止进程组，关闭等待在途操作结束。仅明确的有界收尾命令可用 `cleanup=True`，不能清除已有取消信号，新取消或关闭可打断收尾。实现按独立短锁维护取消代数，不在锁内启动、终止或等待进程。见[执行与隔离](guide/03-isolation.md)。

## 6. 产品边界

### 6.1 OpenCode

选择 OpenCode 时补齐布尔选项 `npmOffline=True`。调用方可显式设为 `False`。`OpenCodeHarness.run()` 把配置中已确定的值传给 OpenCode 子进程的 `npm_config_offline`。该选项控制 npm 获取依赖的方式，不限制模型请求。沙箱为 OpenCode 的 HOME、XDG 各目录和 TMPDIR 提供本轮独立路径。

`task` 的 `input.task_id` 和 `metadata.sessionId` 分别映射到 `SubagentToolCall.requested_session_id` 和 `session_id`。重放时仅在请求指定过编号时写入 `task_id`，即使调用失败也保留原请求。`task_id` 显式为非字符串、带有无法表达的额外请求参数，或 `metadata.parentSessionId` 与所在会话矛盾时，完整交互仍由 `CustomToolCall` 保存，不据此发布子调用结果。

`import → run --format json --thinking --auto → export`。默认导入转换 `ask` 为 `allow`，保留明确拒绝并禁用 question，直接传入 `ask` 时校验拒绝。无产品导入或权限配置时默认拒绝。保持权限规则顺序及会话拒绝边界。运行临时文件仅在本轮 cache 内生成，退出清理。环境与工厂契约见[产品手册](guide/reference/05-harness-contracts.md)。

运行中确认含工具调用（`tool`）的消息，其已完成的 `text`、`reasoning` 与 `tool` NDJSON 事件按序实时交付（避免把不带 `summary` 标记的纯文本压缩摘要误交付为 `Answer`）；纯文本消息与收尾阶段仍经 `export` 核验会话、导入前缀、父子消息链接、观测 part 与真实完成态，并对已实时交付的 part 去重（不产生重复 `TurnContext`）。若 `export` 失败（非取消、非超时）、`readExport` 校验失败、流式事件与导出矛盾或协议损坏，则终态为 `FAILED_CONTEXT_VERIFY`（已交付记录保留）。末条必须为无错误普通 assistant 且 `finish=stop`。取消后可有界导出已完成前缀，取消不会因收尾成功变为成功。坏协议或校验失败优先按上述规则归类，良构但不能无损表达的结构判不支持；运行失败优先。子会话仅凭可验证的产品证据索引，不保证实时可见。

`Compaction` 以完成的摘要及其父标记定位替换前缀；映射到公共 turn 边界，保留可恢复的尾部与可选自动续跑提示。摘要不计作普通回答，合成续跑不计作用户输入。投影先确定有效历史，再解析附件与技能；不重新生成旧摘要，不重发失效材料。连续压缩不得复活历史；不能映射消息分组、溢出重投、未知内部消息、已裁剪工具结果等明确拒绝。配置阶段拒绝 `auto_prune=True`，运行期同时设置 `OPENCODE_DISABLE_PRUNE=1` 与 `compaction.prune=False` 禁用产品 prune，不禁用自动压缩。

先核对工具名和调用 ID，再判断调用是否结束。身份完整但仍在执行的工具不能补造回执。`completed` 需要 `output`，空字符串是有效输出；`error` 需要错误信息。请求与回执完整时，`OpenCodeSerializer` 无法无损转成标准工具类型就用 `CustomToolCall` 保存，继续读取后续消息。缺少工具名、调用 ID 或必要的回执字段时，主会话为 `FAILED`，已写入的记录保留，损坏的调用和后面的回答均不写入历史。独立子会话须另行核对身份。

### 6.2 Native

通过 `Execution` 运行独立 `python -I` 传输进程，凭据和附加头走 stdin。使用 OpenAI-compatible 非流式请求，逐次处理响应、工具请求和反馈；只运行明确授权的 `run_command`。支持推理字段差异，协议错误、截断与明确拒答不算成功。最后必须有有效回答。不能重放的压缩、工具或产品声明明确拒绝。

### 6.3 Codex

Codex 通过本机 `codex exec` 接入 Responses 协议。`CodexHarnessFactory` 只接受 `sandbox`（`read-only`、`workspace-write` 或 `danger-full-access`）和 `search` 布尔值；批准策略始终为 `never`。缺省 `sandbox`／`search` 时在运行期按抽象字段 `allow_commands`／`allow_web` 投影（`allow_commands=True` 投影为 `danger-full-access`，否则 `read-only`；`allow_web=True` 写入 `web_search = "live"`）；`auto_compact=False` 在 `config.toml` 顶层写入 `model_auto_compact_token_limit = 1000000000`；`auto_prune=True` 与 `allow_subagents=True` 在 `canCfgBuilderWorks` 拒绝。显式 `options` 与抽象字段矛盾时一律报 `ValueError`。`OPENAI` 与 `OPENAI_COMPATIBLE` 均静态接受并映射为 Codex `responses`，供应商不兼容在运行期失败。API 密钥与自定义请求头均经单次命令环境变量透传（`env_key` / `env_http_headers`），不以明文落盘。当运行环境为 `sandbox` 模式时，外层 `bwrap` 已提供原路径白名单隔离，内层 `workspace-write` 自动映射为 `danger-full-access` 以避免嵌套沙箱冲突。`CodexHarnessFactory.getProvidedModelList()` 不启动子进程，仅只读解析本机 `$CODEX_HOME`（或 `~/.codex`）下的 `models_cache.json` 与 `config.toml`（跳过符号链接，异常安全降级为 `()`）。

每轮由 `CodexSerializer` 从 `AgentContext` 重新生成最小产品私有输入：系统提示、指令文件和 `_resolveSkills()` 材料合并到临时 `model_instructions_file`，当前轮的 `File` 保持为对象直到 CLI `-i` 边界。声明工具无法无损表示时拒绝。首轮不带 rollout；有历史时生成包含 `session_meta` 与受支持 response item 的 rollout，并使用确定性 UUID-like thread ID。`CodexHarness` 不持有会话状态；它在 `cfg.env.owned_paths` 下创建本轮 `CODEX_HOME`，以 stdin 传入 prompt 并以字面量 `-` 结尾，随后删除临时目录；清理失败即失败。

JSONL 按终态条目交付。开始和进度事件不入上下文。Codex 0.179.0 的裸 `tool_call` 只有 ID 和工具名，可包围具体操作，也可单独出现，无法据此推断执行结果。`command_execution` 按命令、合并输出和退出码投影为 `BashToolCall`，命令失败不等于整轮失败。`file_change` 只报告一组路径和变更种类，缺少正文和编辑位置，整组保留为一个 Codex 专属 `CustomToolCall`。搜索、MCP、协作、任务列表及带载荷的工具事件也保留为产品专属记录，request 只取可见入参，response 保留终态条目。重放时生成配对的函数调用和输出，不重新执行工具。

推理和回答分别交付为 `Reasoning` 和 `Answer`。成功必须同时具备完整 agent message 与正常 `turn.completed`；取消、坏协议、运行失败和不支持的图片/PDF 分别保持真实终态。`turn.completed.usage` 中观测到的真实 token 总数（优先 `total_tokens`，否则 `input_tokens + output_tokens`，不重复累加 `cached_input_tokens`）写入 `CodexContext.token_usage`，并由 `Harness.__call__` 自动回填到 `AgentResult.token_usage`；缺失时为 `None`。

### 6.4 跨产品残留不变量

一次 Harness 运行及其清理完成后，产品只能留下调用方持有的 `AgentContext`。产品拥有的 session database、rollout、state sqlite 和其他临时文件都必须位于本轮运行目录，并在清理时删除；清理失败使本轮失败，同时保留已经发出的上下文前缀。host 模式可以读取调用方已有的配置和认证材料，但不得把它们作为产品状态或临时文件的写入目的地。
