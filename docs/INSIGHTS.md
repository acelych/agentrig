# 迭代交接：执行入口与 Harness 交付

## 从 `5f0d18c` 迁移

本轮事件接口按议案 #1、#3 迁移：`result.turns` 改为 `result.getTurns()`，`getTurnsIter()` 改为读取 `getEventIter()` 中对应会话的 `event.turn`。每条更新引用一条原记录，主终态交付后迭代结束。`AgentContext.turns` 仍是完整历史。议案 #4 的 OpenCode 工具处理边界见[产品契约](AGENT.md#61-opencode)。

旧版 `acme` 接入实验中，产品把回答写进历史却漏掉 `on_turn`。从空会话运行，结果是 `SUCCEEDED`、`result.turns` 为空、`ctx.turns` 只剩 `Answer`。写回与通知需要一起完成。

- `Agent.arun` 接管 `_start`，去掉 `background`。`run` 调用 `arun` 后等待 `result.join()`，保留调用线程被中断时的取消与收尾。工作线程的 `SystemExit` 改用[执行状态](AGENT.md#31a-统一执行状态)表达，替换原同步重抛预期。
- 公共流程从 `Harness.run` 移到 `__call__`。产品把 `_run` 换成 `run(execution, hctx, emit)`，用 [emit](AGENT.md#32-harness-通信契约) 交付原生片段。议案 #2 方案 3 由 `Harness` 按父会话回执报告每次子调用的结果，同一个子会话可以再次运行。`AgentEvent.timestamp` 自动记录交付时刻。

以下保留上一轮的设计背景和验收记录。

## 2026-12-14 设计修订

`9985390` 确立设计基线，`dd16bba` 是尚未通过结构检查的开发快照。本轮要让调用方能直接编辑常驻上下文，并从同一轮结果观察执行过程。**子会话扁平化是明确的设计选择**：父会话只保存自己实际收到的交互，调用方从 `result.subagent_ctxs` 查看各层子会话。保存和重放父会话无需取得子历史。

`130e5f2` 修订了上下文写回、工具独占和 JSON 操作。后续讨论进一步明确了工具归属：**下游提供工具类型和业务参数，Agent 负责构造实例**。本轮修订见[类图](mmds/agent-class-model.mmd)、[契约](AGENT.md)与[设计哲学](PHILOSOPHY.md)。以下快照记录和验证结果不代表新接口已实现。

### 已完成的改动

- `run` 等待收尾，`arun` 立即交付同轮结果。移除 `stream`、`astream`。`Harness.run/_run` 改为返回产品 `Status`，Agent 在收尾及释放运行锁后发布主终态；自定义 Harness 也需要迁移。
- `AgentResult` 保留 `status`、`turns`、`subagent_ctxs`、`clits`、`events`。三个迭代器独立计数，读取不会删除记录。`events` 是 `(Status, session_id)` 列表，`getEventIter()` 不随终态退出。`Status.base()` 支持错误分段。CLI 服务从 `start()` 到 `stop()` 共享一份可观察的结果。
- 常驻区改为 `system`、`instructions`、`tools`、`skills`。新增通用与产品专用工具声明、技能调用记录。Native 和 OpenCode 迁移到 `deserialize(actx, hctx)`。Harness 选择增量，Serializer 负责合入；移除了原来的消费游标。
- 委派记录改用 `session_id`，父会话只保存启动请求和实际回执。OpenCode 从能核验父子关系的导出中提取各层独立子会话。看不到子历史不能推断子代理没有工作，也不能保证实时进度。
- 迁移测试和乘法示例。Guide 恢复原教程案例、参考手册逐类说明和使用边界，按新接口重写执行观测、取消及并发示例。

## 设计取舍与待迁移行为

### 上下文所见即所得，备份由调用方决定

无论使用哪个 Harness，调用方传入的 `AgentContext` 就是本次读写的会话。Harness 应遵守读写契约，框架无需为防范错误实现而默认复制整段历史或在失败时暗中恢复旧副本。需要保留原会话的下游，可以在启动前显式选择工作分支：

```python
working = ctx.fork()
result = agent.run(working, prompt)
```

此时原 `ctx` 保持原样，`working` 拥有独立身份和历史。需要持久化备份时可先 `ctx.save()`。没有备份需求就直接 `agent.run(ctx, prompt)`。运行中的观察入口仍是 `AgentResult`；共享引用不意味着允许并发编辑同一上下文。文件路径也不会自动保存文件当时的内容。

快照中的 `Agent._candidate(context, turns)` 构造了第二份 `AgentContext`，手动复用原身份。挂载 CLI 工具后，还要让 `persist` 经历一次 JSON 往返，并深拷贝历史。迁移时删除这层复制。`_run(execution, actx, hctx, result, on_turn=None)` 显式接收原会话和产品投影，让产品把增量直接合入 `actx`。`on_turn` 只通知已写入的记录，结果引用同一批对象。内置产品与下游扩展都要更新签名和回调职责。

最终以主会话第一条有效输出为保留边界。投影时暂存 Prompt，不提前暴露给结果读者。零输出时收尾移除这条输入；已有输出时保留 Prompt 与可信前缀，不要求最终回答成功。执行与计量都在独占原会话时临时登记 CLI 技能，拒绝同名冲突，释放占用前只移除本次登记项。

### CLI 连接按 Agent 隔离，业务通信留给下游

快照允许跨 Agent 借用同一工具实例。A 完成一轮、B 随后使用该实例时，A 的 `close()` 仍会遍历挂载工具调用 `stop()`，可能误停 B。`Agent._pending_cleanup` 原本想通过保存未清理的轮次来区分责任，未进入实现。

`130e5f2` 仍允许传入实例，需要判断两个 Agent 是否在争用同一工具。现在由 `builder.clits.add(FindingTool, inbox, project="AgentRig")` 记录类型和参数，`Agent(builder)` 取得运行配置后才创建工具。基类先设置 `self.cfg`，调用 `hookInit(inbox, project="AgentRig")`，再校验 `schema()`。两个 Agent 即使复用同一蓝图，也只共享下游显式传入的业务对象，各自的工具实例和连接从构造时就已分开。无需挂载锁或轮次归属表。

`CliToolConfigBuilder` 解决的是内存装配。复制蓝图保留类型和参数引用，增删声明互不影响。配置文件完全忽略 `clits`，加载后由应用重新登记工具。因此不需要把 Python 类名写进 JSON、动态导入下游模块或为业务对象定义序列化协议。

快照已按 Agent 设置 `AGENTRIG_TOOL_SOCKET_DIR`，但目录仍由 `agentrig/agent.py` 在 `/tmp` 下创建。迁移到 `HOME_CACHE/clits/<实例目录>/<工具名>.sock` 后，跟随自定义 HOME，沙箱仅授权本实例目录。环境变量决定客户端连接哪个 Socket；Python 端仍需确保一个 Agent 无法停止另一个 Agent 的服务。还需验证 Unix Socket 路径长度限制和目录回收。

### 通用 JSON 操作归 `Json`

`ToolDesc._copyJson(value)` 用于隔离嵌套输入与导出值，并把 `Mapping` 转为普通字典。它调用 `ToolCall.validateJsonValue()`，导致工具声明依赖调用记录；CLI 也借用同一校验方法。通用 JSON 规则应由 `Json` 统一提供，工具对象只决定自身字段的含义和何时需要独立副本。

目标接口为 `Json.validate(value)` 和 `Json.copy(value)`。前者只检查，后者在构造和导出声明时隔离嵌套容器，将 `Mapping` 规范化为普通字典。迁移 `ToolDesc._copyJson` 和 `ToolCall.validateJsonValue` 的调用者，保留领域对象自己的字段约束。读取本轮结果不复制记录。

## 尚未完成的验收

1. **迁移 CLI 入口并恢复结构检查。** 将乘法示例和测试迁到 `builder.clits.add()`、`hookInit()` 与 `Agent(builder)`。验证内存复制和文件加载的差异、同一份声明构造多个 Agent、跨轮业务状态、独立回收和构造失败回滚。`dd16bba` 的成员检查曾仅报告缺少 `_pending_cleanup`，该字段已从目标模型撤回。
2. **核对上下文写回与跨产品计量。** 验证主历史只写一次、结果共享引用、后续轮次不扩展旧结果。静态检查还发现 `Harness.tokenUsage()` 可能传播投影的 `NotImplementedError`。用含 `Compaction` 的合法历史交给 Native 检验：无法准确计量应返回 `None`，与非法输入区分。
3. **补齐联调证据。** 检查真实请求中的默认装配和显式声明，区分指导文本与正式工具定义；核对下游 Harness 迁移和指南示例。

### 已有验证及其边界

各批次定向验证发生在不同工作树状态，不能相加当作最终回归。上下文与持久化 34 项通过；结果与 CLI 85 项通过、1 项跳过；OpenCode 入口 169 项通过。Native 批次有一项超时夹具修正后单独通过。Agent、取消和 CLI 测试按范围分批执行，部分环境用例跳过。结构检查、配置入口和 CLI 联调一批为 18 通过、1 失败；最终成员检查结果见上文。

OpenCode 1.19.5 CLI 配合本地假模型验证了第一层子会话、权限和压缩，多层及异常关联使用替身。真实模型套件只收集了 2 个用例，未运行；缺 `bwrap` 的沙箱路径未实测。未做最终全量回归，也未逐段运行 Guide 示例。

---

## 历史讨论：直接交付记录与子代理上下文

> **历史讨论稿**。以下提案已由[正式契约](AGENT.md)取代。最终采用 `AgentResult.subagent_ctxs` 扁平索引独立子会话；父 `SubagentToolCall` 仅保留委派请求、响应及可选 `session_id`。下文的递归引用和代码示例不是现行接口。

### 目标：减少调用方需要理解的概念

让用户更轻松上手，让项目更容易维护，是这次调整的首要目标。优先删除重复状态、回查步骤和不必要的关联机制，而不是为理论上的完整性增加对象、字段和管理层。

调用方应当可以从一次执行结果直接查看本次记录，并从一条子代理调用直接查看它的内部会话。

### AgentResult 直接引用本次 turn

当前结果倾向于通过 `added_turn_ids` 提供回查线索，并用 `turns` 表示数量。调用方已经持有上下文，却仍要自行按 ID 找出本次记录。

更直接的方向是让 `AgentResult.turns` 保存本次交付的 `TurnContext` 实例引用：

- 元素与追加进调用方 `AgentContext.turns` 的对象相同，不深拷贝正文，也不制造另一份事实。
- 序列固定本次交付范围，例如以 tuple 保存引用；不能直接引用持续增长的整个 `context.turns` 列表。
- 删除重复维护的 `added_turn_ids` 和数量字段。数量通过 `len(result.turns)` 得到，身份通过各 turn 自身的 `id` 得到。

“不保存正文副本”不应被扩大解释成“结果只能返回索引”。唯一真相源约束的是事实不能重复维护，不排斥多个对象引用同一份记录。

固定记录范围也不等于冻结记录内容：若调用方修改某个 turn，共享引用会观察到同一对象的变化。这种引用语义应明确说明，而不伪装成不可变快照。

### 从 SubagentToolCall 直接进入子会话

子代理调用包含两层事实：父会话中的一次委派，以及子代理内部的完整交互。`SubagentToolCall` 仍负责委派参数、执行状态和返回结果；子代理内部的推理、工具操作、回答及压缩记录则属于子 `AgentContext`。

倾向的方案是在 `SubagentToolCall.context` 中直接引用获取到的子 `AgentContext`。如果产品无法提供子会话，字段为 `None`，不使用最终输出拼造一个看似完整的上下文。

不再同时在 `AgentResult` 上增加需要匹配的 `subagent_contexts` 集合，也不增加一组重复维护的“已获取”“是否完整”等状态。访问路径保持唯一：

```python
result = agent.run(context, prompt)

for turn in result.turns:
    if isinstance(turn, SubagentToolCall) and turn.context is not None:
        for child_turn in turn.context.turns:
            ...
```

这是拟议接口示例，不是当前版本的用法说明。

### 记录关联与模型输入的边界

子上下文独立于运行中的子 Agent，可以在执行结束后继续存在。接入这些记录不意味着通用执行库需要创建、调度或长期持有子 Agent。

能够查看子会话，也不意味着把子会话的全部内容展开进父模型输入。父模型通常消费子代理返回的结果；内部记录用于查看、保存和恢复。产品适配器应保持实际的父子上下文边界。

产品侧 `task_id` 只是定位子会话的线索，不能直接当成公共 `AgentContext.id`。子会话的获取与翻译属于产品适配层，普通调用方不应自行操作原生导出协议。

### 持久化与续调：先核实事实，再增加机制

持久化优先沿对象关系处理：保存父上下文时能够保存其中的子上下文，避免要求用户另行维护一个上下文仓库。但具体文件表示、恢复能力和引用处理尚未确定。

子代理可能被续调，多条调用可能关联同一个原生会话。先前讨论过“共享一个不断增长的子上下文，再为每次调用保存增量边界”，但暂不采用这一扩展方案。它提前引入了身份共享、旧结果可变性和增量管理，可能让简单使用变得复杂。

下一步应核实 OpenCode 能提供什么：

- 能否从调用结果可靠定位并获取子会话，何时能够取得完整记录。
- 续调时返回的是同一会话的扩展历史，还是可独立交付的一段记录。
- 获取到的子上下文能够用于哪些恢复场景，哪些只能用于查看。
- 保存父子记录时，是否真的存在需要处理的共享引用或循环，而不是预先假设它们一定存在。

这些事实确定后，再选择满足实际使用的最小表示。目标是直接交付记录、就地查看子会话，并让同一事实只有一个维护入口。
