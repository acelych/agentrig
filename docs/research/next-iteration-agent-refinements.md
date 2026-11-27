# 下一轮 `kplibr.agent` 迭代研究与设计讨论记录

> 历史来源说明：本文按提取时原文保留，记录独立包形成之前的讨论；旧包名、源码路径和 OpenLibr 文档链接不代表 AgentRig 当前入口。

- **基线版本**：代码 `534ebb1` / 文档 `b04e615`
- **文档性质**：架构讨论、实证调研与迭代决策记录。UML 类图（[agent-class-model.mmd](../mmds/agent-class-model.mmd) 与原 OpenLibr 仓库的 `workflow-control-plane-class-model.mmd`）已按本记录同步；主设计文档与 `PENDING-CODE-ALIGNMENT.md` 同步完成前，交付团队不据此修改代码。

---

## 一、已达成共识的 4 项改进（待正式建模）

### 1.1 `Agent.execution` 更名为 `Agent.exe`，`Harness._execute` 更名为 `Harness._run`

- **动机**：
  - `execution` 作为 `Agent` 的高频公开成员名称偏长；且配合 1.3 将动态环境变量迁回 `EnvConfig` 后，调用方日常与执行设施交互集中在 `agent.exe.execute(...)` / `agent.exe.cancel()`，`exe` 更简短直观（Python 中 `exec` 撞内置函数，统一使用 `exe`）。
  - 为避免 `Harness` 的子类钩子名 `_execute` 与 `Execution.execute` 产生词面歧义，`Harness` 的模板方法与抽象钩子统一命名为公开 `run(...)` 与受保护 `_run(...)`（Python 语法天然允许 `run` 与 `_run` 共存）。
- **涉及范围**：`Agent.exe`、`Harness._run`、UML 类图及所有下游引用与文档。

### 1.2 `Agent` 支持上下文管理器协议（`with` 语句）

- **目标用法**：支持 `with Agent(builder) as agent:` 管理 `Agent` 从创建到关闭的完整生命周期，同时继续保留显式 `agent.close()`。
- **行为契约**：
  - `__enter__(self) -> Agent`：若 `Agent` 已关闭或处于 `CLOSING`（可重试关闭态），抛出 `RuntimeError`；否则返回 `self`。
  - `__exit__(self, exc_type, exc_val, exc_tb) -> Literal[False]`：直接调用 `self.close()`，**不吞任何异常**。
  - 若 `close()` 释放失败：异常照常向外传播，`Agent` 维持现有 `CLOSING` 与未释放句柄语义，允许外部捕获后再次调用 `agent.close()` 重试。

### 1.3 `env_vals` 唯一配置权威归位 `EnvConfig`，并反转 `requested_*` 命名

- **现状问题**：
  1. 当前 `EnvConfig.env_vals` 保存构造期冻结初值，而 `Execution._env_vals` 另外维护一份运行期可变环境变量表，并提供 `env_vals()` / `setEnv` / `updateEnv` / `unsetEnv`。这在同一 `Agent` 内制造了两份口径不同的环境变量状态，削弱了 `AgentConfig` 作为唯一运行配置管理者的权威。
  2. 当前 `EnvConfig` 把 `requested_workspace` / `requested_paths` 暴露为公开字段，而把运行期展开值占用了 `workspace` / `paths`。结果是面向用户的配置字段带着浓重的内部实现味（`requested_*`），且与 `EnvConfigBuilder` 的同名字段语义错位（配了 `None` 读出来却是非空临时路径，配了 1 条路径读出来却是 20 条系统白名单）。
- **目标重构**：**反转命名归属**——让 `EnvConfig` 上干净的无前缀字段与 `EnvConfigBuilder` 严格 1:1 同名同义，代表冻结后的用户配置；运行期物化／合并／动态变更后的实际生效状态统一采用 `runtime_*` 命名：

| 维度 | 用户配置字段（冻结，与 `EnvConfigBuilder` 同名同义） | 运行期实际生效状态（`AgentConfig` 唯一运行权威） |
| --- | --- | --- |
| 工作目录 | `workspace`（`Optional[Path]`，未指定即为 `None`） | `runtime_workspace`（必为实际 `Path`，未指定时为 Agent 自有临时目录） |
| 路径白名单 | `paths`（仅调用方声明的原始 `(Path, bool)` 列表） | `runtime_paths`（自动合并 `Factory.getRequiredPaths` 后的最终白名单） |
| 环境变量 | `env_vals`（调用方声明的冻结初始映射） | `runtime_env_vals()`（运行期可变快照，内持线程锁，提供 `setEnv` / `updateEnv` / `unsetEnv`） |
| 运行模式 | `mode`（`"host"` 或 `"sandbox"`） | 同左（运行期不可变） |

- **关键不变量**：
  - `toBuilder()` 彻底消除 `requested_*` 特殊分支，直接 1:1 复制 `cfg.env.workspace`、`cfg.env.paths`、`cfg.env.env_vals`、`cfg.env.mode`，绝不把临时目录句柄、产品自动附加路径、运行期注入凭据或 `host` 模式采集的宿主机变量带回静态蓝图。
  - `host` 模式下，运行期环境变量表在构造时以当前进程环境副本叠加静态 `env_vals` 初始化（绝不修改宿主 `os.environ`）；`sandbox` 模式下仅以静态 `env_vals` 初始化。
  - `Execution` 不再持有 `_env_vals` 或任何配置状态；每次 `execute(argv, ..., env=None)` 直接读取 `self._cfg.env.runtime_workspace`、`self._cfg.env.runtime_paths` 与 `self._cfg.env.runtime_env_vals()`，再叠加单条命令局部 `env` 覆盖。
  - 下游动态改环境变量的路径统一为 `agent.cfg.env.updateEnv(...)` / `setEnv(...)` / `unsetEnv(...)`。

### 1.4 扩充标准 `ToolCall` 子类，减少 `CustomToolCall` 落回（含 OpenCode 1.19.4 实测全量清单）

- **动机**：当前标准 `ToolCall` 子类仅有 `ReadToolCall`、`EditToolCall`、`GrepToolCall`、`BashToolCall`。
- **OpenCode 1.19.4 实测全量内置工具盘点**（通过本机 `opencode 1.19.4 run --format json --thinking --pure` + 本地模拟 OpenAI-compatible 服务端抓包取得完整 `tools` schema、`stdout` 事件、`opencode export` 与 SQLite `opencode.db` 存储）：
  - 在 headless `opencode run`（`build` agent）下，OpenCode 自动拒绝 `question` / `plan_enter` / `plan_exit`，向模型暴露的全部内置工具恰好为 **10 个**：

| 工具名 | 必填／可选参数（实测 schema） | 实测 `export` / `stdout` 的 `state` 结构 | 建议归属 |
| --- | --- | --- | --- |
| `read` | `filePath*`, `offset`, `limit` | `output`: 带行号正文；`metadata`: `{truncated}` | 已有 `ReadToolCall` |
| `edit` | `filePath*`, `oldString*`, `newString*`, `replaceAll` | `output`: 状态文本；`metadata`: `{diff, ...}` | 已有 `EditToolCall` |
| `grep` | `pattern*`, `path`, `include` | `output`: 匹配文本；`metadata`: `{matches, truncated}` | 已有 `GrepToolCall` |
| `bash` | `command*`, `timeout`, `workdir` | `output`: 合并输出；`metadata`: `{output, exit, truncated}` | 已有 `BashToolCall` |
| `write` | `filePath*`, `content*` | `output`: `"Wrote file successfully."`；`metadata`: `{diagnostics, filepath, exists, truncated}` | 建议新增 **`WriteToolCall`** |
| `glob` | `pattern*`, `path` | `output`: 匹配路径列表（依赖 `ripgrep`）；`metadata`: `{truncated, ...}` | 建议新增 **`GlobToolCall`** |
| `webfetch` | `url*`, `format`（`text`/`markdown`/`html`）, `timeout` | `output`: 抓取正文；`title`: `"<url> (<content-type>)"`；`metadata`: `{truncated}` | 建议新增 **`WebFetchToolCall`** |
| `task` | `description*`, `prompt*`, `subagent_type*`, `task_id`, `command` | `output`: `<task id="ses_..." state="completed">\n<task_result>...</task_result>\n</task>`；`metadata`: `{parentSessionId, sessionId, model, truncated}` | 建议新增 **`SubagentToolCall`**（轻量扁平） |
| `todowrite` | `todos*`（`[{content*, status*, priority*}]`） | `output`: JSON 数组；`metadata`: `{todos, truncated}` | 保留为 `CustomToolCall`（产品专属规划表） |
| `skill` | `name*` | 按名加载 skill 文件内容 | 保留为 `CustomToolCall`（产品专属加载器） |

- **`task`（Subagent）真实存储格式关键发现**：
  - 在 `opencode.db` 的 `session` 表中，OpenCode 为子代理新建了一行独立记录（通过 `parent_id` 指向父 `session_id`，`agent="general"`，`permission` 自动追加拒绝嵌套 `task`），其子消息与部件存在该子 `session_id` 下。
  - 但在 `opencode export <parent_session_id>` 中，**完全不包含子会话的内部 `messages`/`parts`**，父导出里只有一条完整的 `tool="task"` 部件（参数 + `<task_result>` 文本 + `metadata.sessionId`）。
  - **建模推论**：`SubagentToolCall` 采用**轻量扁平模型**（记录 `description`、`prompt`、`subagent_type`、`output` 及可选 `task_id` / `subsession_id`）与 OpenCode 真实的 `export`/`import` 契约完全吻合，无需引入跨会话递归导出与重建复杂度。
  - 若补齐 `WriteToolCall`、`GlobToolCall`、`WebFetchToolCall`、`SubagentToolCall`，OpenCode 10 个内置工具中有 8 个覆盖到标准层，仅 `todowrite` 和 `skill` 留在 `CustomToolCall`。

---

## 二、议题 5：流式观测与异步调用——从时序图与实测收敛到增量 `TurnContext` 方案

本节先用时序图和本机 OpenCode 1.19.4 实测证据核验真实数据流，最终确立**零新事件类、由 `HarnessSerializer.deserialize(source) -> List[TurnContext]` 驱动的增量收集方案**。

### 2.1 时序图 1：增量反序列化与实时流式收集（Native vs OpenCode）

```mermaid
sequenceDiagram
    autonumber
    participant C as 调用方 (CLI / LibView / Workflow)
    participant A as Agent (run / stream)
    participant H as Harness (Native / OpenCode)
    participant S as HarnessSerializer (无状态)
    participant X as Execution (agent.exe)
    participant P as 子进程 (transport.py / opencode / tool)

    C->>A: run / stream(context, prompt)
    A->>A: 校验锁/状态，追加 Prompt，创建唯一 AgentResult
    A->>X: resetCancellation()
    A->>H: run(exe, context, result, on_turn=...)
    H->>S: serialize(context, runtime_workspace)
    S-->>H: HarnessContext (含原生输入结构与已消费游标)
    Note over H: 进入子类模板钩子 self._run(exe, HarnessContext, result, on_turn)

    alt OpenCodeHarness 路径 (HarnessContext = OpenCodeContext)
        H->>X: execute([opencode, --version], timeout=10, env=...) [短阻塞]
        X-->>H: ExecutionResult
        H->>X: execute([opencode, import, file], timeout=30, env=...) [短阻塞]
        X-->>H: ExecutionResult
        Note over H,P: ★ 长耗时核心段：opencode run --format json --thinking
        H->>X: execute([opencode, run, ...], env=..., on_stdout=逐行回调)
        X->>P: spawn bwrap/host 子进程
        loop 子进程运行期间，逐行读取 stdout（实测为 Step / Part 完成级）
            P-->>X: flush 一行 NDJSON (step_start / reasoning / text / tool_use / step_finish / error)
            X-->>H: on_stdout(line) 实时交付该行
            H->>H: 将原生 part 按 messageID 归入 OpenCodeContext.document["messages"]
            H->>S: deserialize(open_code_context) [按 part.id 游标增量翻译]
            S-->>H: List[TurnContext] (本次新增 Reasoning / Answer / ToolCall)
            H->>A: on_turn(turn) 推送至队列
            A->>A: 调用方线程安全追加 context.turns.append(turn)
            A-->>C: stream() 实时 yield 该 TurnContext
        end
        P-->>X: 子进程退出
        X-->>H: ExecutionResult
        opt 兜底核对（可选 opencode export 按 part.id 幂等合并）
            H->>S: deserialize(open_code_context) [跳过已消费 part.id]
            S-->>H: 补齐任何遗漏 TurnContext（正常路径为空）
        end
    else NativeHarness 路径 (HarnessContext = NativeContext)
        loop 每轮模型交互，直到无 tool_calls / 失败 / 取消
            H->>X: execute([python, -I, transport.py], stdin=payload, timeout=...)
            X->>P: spawn HTTP worker
            P-->>X: HTTP 响应
            X-->>H: ExecutionResult
            H->>H: 将原生 OpenAI assistant 消息追加进 NativeContext.messages
            H->>S: deserialize(native_context) [按 messages 游标增量翻译]
            S-->>H: List[TurnContext] (Reasoning / Answer)
            H->>A: on_turn(turn) 推送至队列
            A->>A: 追加 context.turns.append(turn)
            A-->>C: stream() 实时 yield
            opt 模型请求了 tool_calls (如 run_command)
                H->>X: execute(argv, stdin=input)
                X->>P: spawn 工具进程
                P-->>X: 工具进程退出
                X-->>H: ExecutionResult
                H->>H: 将原生 tool 结果追加进 NativeContext.messages
                H->>S: deserialize(native_context) [增量译出完整 ToolCall]
                S-->>H: List[TurnContext] (ToolCall)
                H->>A: on_turn(turn) 推送至队列
                A->>A: 追加 context.turns.append(turn)
                A-->>C: stream() 实时 yield
            end
        end
    end

    H->>S: deserialize(HarnessContext) [幂等收尾，兼容仅结束时出结果的批处理产品]
    H-->>A: 返回同一 AgentResult
    A->>A: result.setContextTurns(context.id, added_turn_ids)
    A-->>C: stream() 末尾 yield 最终权威 AgentResult (run() 直接返回)
```

### 2.2 时序图 2：异步调用（`asyncio`）与并发取消的桥接关系

```mermaid
sequenceDiagram
    autonumber
    participant L as 调用方 Async 事件循环 (FastAPI / 并发脚本)
    participant A as Agent (arun / astream)
    participant W as 工作线程 (同步 Harness.run)
    participant X as Execution (agent.exe)

    L->>A: await arun(...) / async for item in astream(...)
    A->>W: 在后台线程启动 Harness.run(..., on_turn=投递异步队列)
    loop 运行期间
        W-->>A: on_turn(turn) -> loop.call_soon_threadsafe(queue.put_nowait, turn)
        A->>A: 在事件循环线程安全执行 context.turns.append(turn)
        A-->>L: yield TurnContext (不阻塞事件循环，无跨线程写 context.turns)
    end
    opt 调用方主动取消 / Task CancelledError
        L->>A: cancel() 或退出 async for
        A->>X: exe.cancel() -> SIGTERM/SIGKILL 终止活动进程组
        W-->>A: 同步路径完成收尾与 result.markCancelled()
    end
    W-->>A: 同步结束，交付最终 AgentResult
    A-->>L: 返回或最后 yield 权威 AgentResult
```

---

### 2.3 本机 OpenCode 1.19.4 CLI `stdout` 实时流实测证据

使用本地模拟 OpenAI-compatible SSE 服务端驱动真实 `opencode 1.19.4 run --format json --thinking --pure`，刻意在 `reasoning` 与 `text` 两个 SSE chunk 之间插入 450ms 延迟、在 `bash` 工具中执行 `sleep 0.6`、并触发 336ms 的 `task` 子代理，实测逐行到达时间戳（进程于 `t+4092ms` 退出）：

```text
t+1672ms  step_start   (Step 1：SSE 分两段推 reasoning，间隔 450ms，随后调用 write)
t+2487ms  reasoning    'Reasoning chunk 1... reasoning chunk 2.'   # 等整段结束后一次性 flush
t+2502ms  tool_use     tool=write status=completed
t+2502ms  step_finish
t+2526ms  step_start   (Step 2：todowrite)
t+2526ms  tool_use     tool=todowrite status=completed
t+2526ms  step_finish
t+2543ms  step_start   (Step 3：bash `sleep 0.6 && echo bash-ok`)
          [648ms 静默：无 pending/running 事件]
t+3191ms  tool_use     tool=bash status=completed
t+3191ms  step_finish
t+3212ms  step_start   (Step 4：webfetch)
t+3213ms  tool_use     tool=webfetch status=completed
t+3213ms  step_finish
t+3235ms  step_start   (Step 5：task 子代理，内部耗时 ~336ms)
          [336ms 静默：无子会话内部事件]
t+3571ms  tool_use     tool=task status=completed
t+3571ms  step_finish
t+3583ms  step_start   (Step 6：最终 text 分两段 SSE 推送，间隔 450ms)
          [470ms 静默：无 chunk A 增量事件]
t+4053ms  text         'Final chunk A... Final chunk B done.'      # 等整段结束后一次性 flush
t+4053ms  step_finish
t+4092ms  进程退出 (rc=0)
```

实测结论非常明确：
1. **确实边跑边实时逐行 flush 到 `stdout`**（从 `t+1672ms` 持续到 `t+4053ms`，不是退出时才吐）。
2. **明确不吐 token 级增量**（`reasoning` / `text` 均在整段 `time.end` 落定时一次性输出完整文本）。
3. **明确不吐工具 `pending`/`running` 状态，也不吐 subagent 子会话内部事件**（`tool_use` 仅在 `completed`/`error` 时输出）。
4. **`stdout` 与 `opencode export` 深比较验证**：对上述 6 步实测的全部 19 个 assistant `part` 逐项执行深比较，`stdout` 事件中的 `event["part"]` 与 `opencode export` 中 `message["parts"]` **19/19 完全深相等（`==` 为 `True`）**；两者差异仅在外层包裹结构（`stdout` 为拍平事件流，`export` 为会话树 + `msg.info`），连步结束原因（A-002 判据）也在 `step_finish.part.reason` 中原样给出。
5. 若未来需要 token 级打字机或工具 `running` 实时态，OpenCode 侧必须切换至本地 HTTP server（`opencode serve`）的 SSE `/event` 接口，无法仅靠 CLI `--format json` 获得。

---

### 2.4 已确认的最终架构方案：增量 `HarnessContext` → `Serializer.deserialize` → 直接流式产出 `TurnContext`

结合上述时序图与 19/19 深相等实证，本轮**放弃引入 `AgentEvent` / `AgentEventKind` 平行事件体系**，确立更简洁、彻底消除双重解析的统一方案：

1. **`Exec` 层零新类**：仅在 `Execution.execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 增加可选流式输出回调，底层由阻塞 `communicate()` 改为边读管道边累积缓冲，仍返回原样 `ExecutionResult`。
2. **修复 `534ebb1` 的反序列化职责错位，升级为增量 `deserialize`**：
   - `OpenCodeContext` 只存纯原生 OpenCode 会话结构（`document`、`system`、`message`）与已消费 `part.id` 游标；`NativeContext` 只存纯原生 OpenAI `messages` 与已消费游标。
   - `HarnessSerializer` 的反序列化契约收口为 **`deserialize(source: HarnessContext) -> List[TurnContext]`**：由 `OpenCodeSerializer` / `NativeSerializer` 真正承担全部“原生结构 → `TurnContext`”的翻译（不再退化为 `destination.turns.extend(source.added_turns)` 空壳），每次调用只翻译游标之后新增的原生项、推进游标并返回新译出的 `List[TurnContext]`，天然幂等。
   - OpenCode 运行中每从 `on_stdout` 收到一行 JSON，就将 `event["part"]` 按 `messageID` 归入 `open_code_context.document["messages"]`，随即调用 `serializer.deserialize(open_code_context)` 产出新 `TurnContext` 并经 `on_turn` 实时推出；Native 每完成一轮 HTTP 或一次 `run_command` 同样把原生消息追加进 `native_context.messages` 后调用 `serializer.deserialize(native_context)` 推出；仅在结束时产出结果的批处理型产品也完全兼容（结束时调一次 `deserialize` 即可）。
3. **直接流式产出 `TurnContext` + 线程安全归口 `Agent`**：
   - `Agent` 暴露 `run` / `stream` / `arun` / `astream`：`stream` 产出 `Iterator[TurnContext | AgentResult]`，`astream` 产出 `AsyncIterator[TurnContext | AgentResult]`。
   - 因为 `deserialize(source)` 不直接写 `context.turns`，在 `stream` / `astream` 中后台线程只把译出的 `TurnContext` 推入队列，由调用方所在线程（或事件循环线程）统一执行 `context.turns.append(turn)` 后再 `yield turn`——**彻底消除跨线程写 `context.turns` 竞态，且流中拿到的对象就是 `context.turns` 里的同一实例、同一 `turn.id`**。
   - 本轮明确流式粒度为 **Turn 完成级**（每完成一段 `Reasoning` / `Answer` 或一条 `ToolCall` 即刻产出），不提前为 OpenCode CLI 根本不吐出的 token 级碎片发明平行事件类。

---

## 三、新补充的 4 项需求与下游反馈（议题 6–9）

### 3.1 议题 6：移除 `Agent.newContext()`，厘清创建与目录存取边界

- **结论**：
  1. **删除 `Agent.newContext()`**：创建新内存上下文直接调用 `AgentContext()`，无上下文一次性调用写为 `agent.run(AgentContext(), "...")`（更短且符合 `AgentContext` 独立于 `Agent` 的本体定位），并补充进 [GUIDE.md](../GUIDE.md)。
  2. **保留 `Agent.loadContext / saveContext / listContexts`**：读取／保存 `~/.agents/agentrig/contexts/` 归知道目录位置的 `Agent` 管理（`AgentConfig` / `AgentConfigBuilder` 明确与 `AgentContext` 解耦，`AgentContext` 保持纯内存记录、不引入任何目录字段或文件系统 I/O）。

---

### 3.2 议题 7：`Prompt` 增加本轮引用技能列表 `skills: list[str]`

- **诉求**：`Prompt` 除文本 `content` 与本轮文件引用 `files` 外，还应能直接声明“本轮调用指定哪些 skill”（存放 skill 名列表，对应 `SystemContext.skills` 中的键）。
- **结构与投影原则**：
  - `Prompt` 增加 `skills: list[str]`（默认空列表），`Prompt.fromInput` 保持向后兼容，可按需支持 `Prompt("...", files=[...], skills=["triage"])` 或三元组简易构造。
  - **按产品能力投影／诚实降级（职责归 `HarnessSerializer`）**：
    - 目标产品存在原生槽位（如原生文件附件参数、原生 skill 调用语法）时，优先写入对应槽位；
    - 目标产品没有对应槽位时，由该产品的 `HarnessSerializer` 确定性地将已解析的文件路径与 skill 引用直接拼接进投影后的本轮 prompt 文本中。
  - `AgentContext` 本身仍只存结构化字段（`content`、`files`、`skills`），不被序列化投影反过来污染；引用不存在于 `persist.system.skills` 的 skill 名时，在 `Serializer.serialize` 阶段失败关闭（fail-closed）。

---

### 3.3 议题 8：默认目录去下游化、目录内容重构、全局默认配置与未来独立产品名 `agentrig`

- **未来独立产品命名记录**：
  - 上游通用执行包未来拆分独立发行时，产品名已定为 **`agentrig`**（意指驱动多产品 Agent 的轻量装备/底座）。
  - **当前节奏**：先不拆分独立仓库或改包名，本轮继续留在 `kplibr.agent` 内演进，仅记录命名，便于后续配置目录与独立发行路线对齐。
- **现状问题与定稿结论**：
  1. `kplibr/agent/utils/configbuilder.py#L146` 当前硬编码了 `Path.home() / ".agents" / "kplibr"`，把下游应用名 `kplibr` 写进了纯上游 `kplibr.agent` 包，违背上游无关下游命名的原则；**现正式定为 `~/.agents/agentrig/`**（下游如 `kplibr` 若需隔离目录可显式传 `root`，否则直接复用上游默认，未来独立发布时也无需再迁移目录）。
  2. 部分下游应用反馈“懒得也不需要自己单独维护 model / provider / harness 选择”，希望上游就能提供一份**全局默认配置**，做到 `Agent(AgentConfigBuilder.loadFrom())` 开箱即用；而像 `kplibr` 这样的正式应用依然可以用自己的业务配置覆盖全局默认（落实“高层覆盖低层”）。
- **目录布局与边界（`~/.agents/agentrig/`）**：
  1. **配置文件组织**：
     - 放什么：`provider_config`（供应商列表、gateway、api_key、自述模型）、可选全局默认项（如 `default_harness` / `default_model` / `default_options`，全部可为 `null`；运行期 `env` 仍绝不落盘）、`revision`，以及 `contexts/` 目录。
     - 拆文件 vs 单文件：`provider_config` 与全局默认配置同存于单份 `config.json`（共享同一目录锁、单一 `revision` 与原子替换，避免 `default_model` 引用已被删除的 provider 造成跨文件不一致）。
  2. **关于“缓存模型”的边界红线**：
     - 切忌重蹈旧 `ModelConfig` / `models.json`（带 `stale` / `sourceRevision`、参与运行期校验的伪本体）的覆辙；
     - `ProviderSpec.models` 本身已随 `config.json` 保存自述模型清单；若确实需要额外磁盘缓存（例如加速 UI 展示 `opencode models --verbose` 或远端 `/models`），必须严格定位为默认目录 `cache/` 下的**纯可丢弃加速提示（best-effort hint）**：删除 `cache/` 不影响任何构建与运行，不带 `revision`，不参与 `validate()` / `build()` 裁决。

---

### 3.4 议题 9：从下游缺陷报告反推的三项全局架构缺口

下游真实运行暴露的三个现象（自定义 Provider 找不到模型、非交互继承宿主 `ask` 权限导致静默拒权、工具失败中止但仍返回 `succeeded`），**不能按单个下游应用的临时补丁思路去修**，而应站在 `kplibr.agent` 全局架构视角，补齐三条跨产品的公共契约：

#### 1. Provider / `ModelSpec` 的自包含投影与 `model.effect` 诚实契约
- **全局问题**：
  - 当前 `OpenCodeHarness`（`kplibr/agent/harness/entry/opencode.py#L478-L482`）在配置了 `provider_config` 时，只把 `npm` 和 `options`（`baseURL` / `apiKey`）投影给产品，丢弃了 `ProviderSpec.models` 和选中 `ModelSpec` 的定义（模型名、`context_window`、`max_tokens`、`effects`）。这导致显式 `ProviderConfig` 仍然隐式依赖宿主机原生 catalog，同一份配置在不同机器上行为分裂，也无法支撑 OpenCode 内部多模型（主模型、subagent、`small_model`）的自包含运行。
  - 更深一层，跨所有 Harness 对 `ModelSpec.effect`（推理强度）的契约不完整：实测 OpenCode 1.19.4 表明，若只在 overlay 里写空 `"variants": {"high": {}}`，CLI 虽不报错但**发往网关的 HTTP 请求完全不含 `reasoning_effort`**（静默空转）；必须显式映射真实参数（如 `"variants": {"high": {"reasoningEffort": "high"}}`）才会真正在 HTTP 请求中携带 `"reasoning_effort": "high"`。
- **全局架构要求**：
  - `AgentConfig` 中的 `ProviderConfig` 应具备完整自包含的模型定义；具体产品在接入显式 `provider_config` 时，须将所涉 provider 的 `ModelSpec` 信息（含 `limit` 与能力配置）完整投影到产品运行配置，彻底切断对宿主机 catalog 的隐式依赖。
  - 所有 `HarnessFactory.validate(builder)` 对 `model.effect` 遵守统一的**诚实 Fail-Closed 原则**：只有在确认该产品与当前 `ApiFormat` 能把 `effect` 真实透传到模型请求时才放行，否则在构建期明确拒绝 `model.effect`，绝不用静默空转伪装支持。

#### 2. 非交互运行包的权限边界与宿主配置隔离
- **全局问题**：
  - `kplibr.agent` 是**非交互、纯编程调用**的执行包，运行期不存在人工确认终端。
  - 当前两个产品的权限默认值严重分裂：`NativeHarness` 采用确定性的默认拒绝（`allowedTools=[]`，不依赖宿主机）；而 `OpenCodeHarness` 既在 `validate()`（`kplibr/agent/harness/entry/opencode.py#L607`）里放行了非交互下不可能成立的 `"ask"`，又在调用方未显式声明 `permissions` 时静默继承宿主机 TUI 配置（常见为 `{"*": "ask"}`），导致任何新接入下游在首次工具调用时都会莫名中止。
- **全局架构要求**：
  - 从包级别明确**非交互执行不支持 `"ask"`**（`validate()` 直接拒绝 `"ask"`，而非推给运行期）；
  - 当调用方未显式声明工具权限时，具体 Harness 不得静默继承不可控的宿主机交互式 `"ask"` 策略（需在“像 Native 一样默认确定性全拒，由调用方显式放权”与“未显式声明 `permissions` 时 `validate()` 报错”之间择一统一，绝不默认全放开 `"allow"`）。

#### 3. 跨产品统一的 `AgentResult` 完成语义：砍掉 `error_kind`，将 `status` 收口为闭合枚举 `AgentResultStatus`
- **全局问题**：
  - `AgentResult.status == AgentResultStatus.SUCCEEDED`（`complete == True`）在本体上代表**模型会话正常到达完成终态**，绝不等同于“底层 OS 子进程退出码为 0”（那是 `ExecutionResult.status == "exited"` 的职责）。
  - 当前 `NativeHarness` 严格核验模型 `finish_reason` 与最终回答，而 `OpenCodeHarness` 只看进程退出码和顶层 `error` event，忽略了会话是否真的正常收尾。
  - 同时，旧 `AgentResult.error_kind` 在全代码库里事实上一直是空壳（所有 `markFailed` 100% 硬编码 `"harness"`，唯一另一值 `"unsupported"` 又与 `status` 完全重复）；强行在 `AgentResult` 顶层维持跨产品错误子分类既会诱导适配器去正则猜外部 CLI 的自由文本报错，又与 `context.turns` 中 `ToolCall.status`（`FAILED` / `REJECTED`）重复建模。
  - 本机 OpenCode 1.19.4 对照实测证实：
    - 权限拒绝中止（`ask_reject_abort`）：`rc=0`，但 `opencode export` 中最后一条 assistant message 的 **`info.finish == "tool-calls"`**，末尾落点为 `tool(status="error")`，无后续恢复；
    - 工具报错后正常恢复（`tool_err_recover`）：`rc=0`，最后一条 assistant message 的 **`info.finish == "stop"`**，末尾为恢复后的正文与 `step-finish(reason="stop")`。
- **全局架构要求**：
  - 所有 `Harness` 统一遵守完成判据：只有会话实际到达正常结束态（且可恢复的中间工具错误之后已继续完成）才允许 `markSucceeded()`；若在失败/被拒工具、长度截断或缺失正常结束标记处中止，必须诚实 `markFailed(error)`。
  - **移除 `AgentResult.error_kind`**（`markFailed(error)` 不再接收 `error_kind`），并将 **`AgentResult.status` 升级为闭合字符串枚举 `AgentResultStatus`**（`PENDING` / `RUNNING` / `SUCCEEDED` / `FAILED` / `CANCELLED` / `UNSUPPORTED`，实现为 `class AgentResultStatus(str, Enum)`，与 `ApiFormat` / `ToolStatus` / `ReasoningState` / `HarnessState` 风格统一）。
  - 在 `AgentResult` 上保持结构克制：控制流看 `status`（`AgentResultStatus`），失败说明看 `error`，工具级失败/拒权明细继续由 `context.turns` + `result.added_turn_ids`（`ToolCall.status` 与 `ToolCall.error`）唯一承载。
