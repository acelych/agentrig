# 02. 执行、流式输出与取消

> 完整签名与行为细则见手册：[03. 运行时与执行设施](reference/03-runtime.md)。

昨天还好好的测试，今天早上一跑，连续失败了三条。你让 Agent 查原因。两分钟后，才想起打开进度面板：还能看到它最开始执行的那条命令吗？

---

## 两种执行入口

`run` 同步运行，`arun` 异步运行。两者都返回本轮的 `AgentResult`，区别是**调用方何时拿到它**。`arun` 直接返回一个会继续更新的结果对象，调用时不用 `await`。

| 入口 | 何时拿到 `AgentResult` | 常见场景 |
| --- | --- | --- |
| `agent.run(ctx, prompt)` | 执行和收尾全部完成后 | 巡检脚本，跑完再生成报告 |
| `agent.arun(ctx, prompt)` | 后台工作启动后立即返回 | 命令行显示进度、网页响应停止请求、同时派出几名审查员 |

只想等任务结束，直接用 `result.join()`。它返回同一个结果，任务已经结束时立即返回。两个面板可以同时等，谁也不会拿走对方的记录。

两个入口接受相同的 `prompt`：

- 纯字符串 `"检查测试失败原因"`
- 二元组 `(content, files)`，附带本轮要读的文件路径
- 三元组 `(content, files, skills)`，再指定本轮要引用的技能名
- 显式构造的 `Prompt(...)` 对象

### 同步运行：只在最后看结论

下面假定你在项目根目录启动脚本，默认产品已获准执行测试命令。如果已经有失败日志，也可以直接把日志作为附件交给 Agent。

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Status

builder = AgentConfigBuilder.default().env.workspace(Path.cwd())
task = "运行测试，查明三条失败是否有共同原因。先不要修改代码。"
with Agent(builder) as agent:
    ctx = AgentContext()
    result = agent.run(ctx, task)

    if result.status is Status.SUCCEEDED:
        for turn in result.turns:
            if isinstance(turn, Answer):
                print(turn.content)
    elif result.status.base() is Status.UNSUPPORTED:
        print("当前产品无法表达这份上下文或不支持所需能力。")
    else:
        print("会话未完成：", result.status.name)
```

假设测试依然失败了三条，Agent 读完日志，指出它们用的是同一个失效的夹具。这一轮完全可能是 `SUCCEEDED`。失败的是测试命令，成功的是排查会话。反过来，即便外部进程退出码是 `0`，响应截断、协议畸形或必要的清理失败仍会影响[会话终态](../AGENT.md#31a-统一执行状态)。

### 异步运行：中途打开进度面板

沿用上面的 `builder` 和 `task`，把同一个任务改成异步运行。终端逐条显示已交付的记录，另一个面板可以稍后再订阅。

```python
from agentrig import Agent, AgentContext, Answer, BashToolCall, ToolCall

with Agent(builder) as agent:
    ctx = AgentContext()
    result = agent.arun(ctx, task)
    for item in result.getTurnsIter():
        if isinstance(item, BashToolCall):
            print(f"[命令] {item.command} -> {item.exit_code}")
        elif isinstance(item, ToolCall):
            print(f"[工具] {type(item).__name__} -> {item.status.name}")
        elif isinstance(item, Answer):
            print(f"[回复] {item.content}")

print(f"[结束] {result.status.name}，新增记录 {len(result.turns)} 条")
```

现在可以回答开头的问题了。只要那条命令已作为记录交付，面板就能看到它。每次调用 `result.getTurnsIter()` 都从本轮第一条记录读起，追上进度后再等下一条。两位读者看到的是同一批对象，互不抢占。即使谁都不读，Agent 也照常工作。

`getTurnsIter()` 等到首条有效输出后，先交付你提交的 `Prompt`，再交付输出。Native 在模型响应和工具结果可用时逐步交付。OpenCode 需要核验最终导出，才能把普通回答、压缩摘要和内部续跑提示分开。窗口里暂时没有新行，不能据此判断进程卡住了。

### 哪个会话有了新记录？

如果检查夹具和数据库连接的工作分给了不同子代理，你可以在 `arun` 返回后用下面的循环替换上例的主记录循环。事件告诉你哪份记录有更新；产品能否在运行中交付子会话，取决于何时能核验它们。例如 OpenCode 通常要等到导出时才有这些记录。

```python
from agentrig import Status

for status, session_id in result.getEventIter():
    if session_id is not None:
        child = result.subagent_ctxs[session_id]
        print(session_id, status.name, len(child.turns))
    elif status not in (Status.PENDING, Status.RUNNING, Status.UPDATED):
        print("主会话结束：", status.name)
        break
```

有两个容易混淆的地方。首先，一名子代理检查完了，另一名可能刚开始，所以要看清事件属于谁。其次，事件告诉你“有更新”，你按 ID 去读时，子会话可能又多了两条记录。要逐条显示，用 `result.getTurnsIter(session_id)`；只想回看通知顺序，直接遍历 `result.events`。

> [!IMPORTANT]
> `getEventIter()` 会一直等下一条通知，看到主会话终态也不会自行退出。上例中的 `break` 是调用方选择的退出条件。别用 `list(result.getEventIter())` 读取历史。

如果你关心的是三道计算题已经答了几题，[乘法示例](../../examples/clitool_multiplication.py) 登记的工具名是 `multiply`。用 `result.getClitsIter("multiply")` 可以逐条读取工具接受的 JSON。工具停止后仍要等主会话收尾，详见[自定义 CLI 工具](06-clitool.md)。

---

## 中途取消任务

关掉面板会停止显示，点击“停止任务”才需要 `agent.cancel()`。即使面板已经关闭，管理任务的一方仍需等到主会话收尾才能退出 `with`。

### 看到第一条失败记录就停止

```python
from agentrig import Agent, AgentContext, Status, ToolCall

with Agent(builder) as agent:
    result = agent.arun(AgentContext(), "逐个排查失败的测试")
    for item in result.getTurnsIter():
        if isinstance(item, ToolCall) and item.status.base() is Status.FAILED:
            agent.cancel()
            break
    result.join()

print("收尾完成：", result.status.name)
```

`cancel()` 请求停止，`break` 关掉面板，`join()` 等收尾。三件事可以分开做。停止显示后又完成的工具调用仍能在 `result.turns` 里看到。若产品到最后才交付记录，看到失败时任务可能已经结束；要响应停止按钮，可以从控制线程直接调用 `agent.cancel()`。

用 `agent.run()` 等待时按 Ctrl+C，Agent 会先取消本轮、等收尾，再把 `KeyboardInterrupt` 抛给你。自己调用 `result.join()` 时，Ctrl+C 只打断等待。若还想停掉任务，在 `with` 内捕获中断，调用 `agent.cancel()` 和 `result.join()` 后再抛出。

### 在 `asyncio` 服务里设置业务时限

`join()` 会阻塞当前线程。在 `asyncio` 服务里，把它交给 `asyncio.to_thread`，事件循环就能继续服务其他连接。下面的巡检在 30 秒后请求取消：

```python
import asyncio
from agentrig import Agent, AgentContext

async def run_with_budget(builder):
    ctx = AgentContext()
    with Agent(builder) as agent:
        result = agent.arun(ctx, "分析整个仓库的测试覆盖情况")
        done = asyncio.create_task(asyncio.to_thread(result.join))
        try:
            await asyncio.wait_for(asyncio.shield(done), timeout=30)
        except TimeoutError:
            await asyncio.to_thread(agent.cancel)
            await done
        except asyncio.CancelledError:
            await asyncio.to_thread(agent.cancel)
            await done
            raise
        return result
```

`shield` 让超时后的代码仍能等待这次收尾。30 秒是应用发出取消请求的时机，实际返回还要等进程和在途回调结束。

取消本身不会让 `Agent` 报废。下一次调用开始时，内部会自动重置取消标记。若 CLI 服务清理失败，原 Agent 要先重试关闭；需要继续排查时，可以把已经释放的上下文交给新的 Agent。

---

## 失败边界与上下文一致性

参数类型不对、`prompt.id` 重复或上下文正被占用时，调用直接抛异常，历史不变。执行开始后，看本轮有没有产生有效的主会话输出：

- **没有输出**：例如投影时发现日志文件缺失，或在第一条输出前取消。收尾后 `result.turns` 为空，`ctx.turns` 与调用前相同，可以修正问题后复用原 Prompt。
- **已有输出**：即使只有一条工具调用或推理记录，之后就失败或取消，`ctx.turns` 和 `result.turns` 也会保留本轮 Prompt 与已交付的记录。重试前先核对已完成的工作，新请求使用新的 Prompt ID。

想让一次尝试只在成功后成为后续工作的起点，可以显式分支：

```python
from agentrig import Agent, Status

trial = ctx.fork()
with Agent(builder) as agent:
    result = agent.run(trial, "根据已有排查记录，提出修复建议")
if result.status is Status.SUCCEEDED:
    ctx = trial
```

`trial` 有独立的会话身份。分支只隔离上下文，工作区文件和外部工具的副作用仍然存在。

---

## 多 Agent 并发协作与关闭

AgentRig 不内置多 Agent 编排引擎。消息总线、任务状态机与路由归上层应用。先想清楚几个 Agent 是要接着上一段对话往下做，还是各自从同一个起点出发。

### 三种常见的多 Agent 协作方式

1. **串行接力，共享同一上下文**：当任务分阶段推进（例如审查员先读代码并指出问题，修复员接着在同一段对话里修改），两个 `Agent` 按顺序共享同一个 `AgentContext` 即可。前一个调用结束后自动释放 `ctx.lock`，下一个 `Agent` 可以立刻接手。

2. **从同一历史分叉，并行探索**：如果已经积累了一段背景分析，想让两名审查员独立给出判断，先 `fork()`。两个分支各有自己的 `id`、`revision = 0` 和新的 `lock`。下面启动第一份任务后，调用方就可以同步等待第二份任务，两者可以并行推进。

   ```python
   from agentrig import Agent

   def compare_approaches(base_builder, base_ctx):
       a, b = base_ctx.fork(), base_ctx.fork()
       with Agent(base_builder) as first, Agent(base_builder) as second:
           left = first.arun(a, "只读检查：三个测试是否共用同一个夹具？")
           try:
               right = second.run(b, "只读检查：三个测试是否复用了同一条连接？")
           finally:
                left.join()
           return left, right
   ```

3. **各自持有独立上下文，通过消息接力**：当实现者与评审者需要多轮来回对答，又不希望把原始日志都复制过去时，只传递选中的回复。下面由调用方决定最多往返三次：

   ```python
   from agentrig import Answer, Status

   def reply(result):
       return "\n".join(t.content for t in result.turns if isinstance(t, Answer))

   def review_loop(coder, reviewer, coder_ctx, reviewer_ctx):
       task = "设计一个纯标准库的 TTL 缓存，说明过期键何时回收。"
       for _ in range(3):
           draft = coder.run(coder_ctx, task)
           if draft.status is not Status.SUCCEEDED:
               return draft
           feedback = reviewer.run(reviewer_ctx, "审查以下方案的内存占用：\n" + reply(draft))
           if feedback.status is not Status.SUCCEEDED:
               return feedback
           task = "请按以下评审意见修改：\n" + reply(feedback)
       return draft, feedback
   ```

### 并发使用时的四条边界

- **单个 `Agent` 实例严格串行**：运行中再次调用 `run`、`arun`、`tokenUsage()`、`copyWorkspace()` 或 `close()` 都会立即抛出 `RuntimeError`。需要并行跑多个任务时，必须创建多个独立的 `Agent` 实例。
- **同一个 `AgentContext` 不可并发运行**：`AgentContext` 公开了实例锁 `ctx.lock`（`threading.Lock`）。如果两个并发 `Agent` 同时传入同一个 `ctx`，后发起者会立刻抛出 `RuntimeError`。外部读写、保存同一个实例时也应协调占用。
- **多个 `Agent` 指向同一显式工作区时无文件锁保护**：如果多个写手同时修改同一个宿主机目录，彼此会产生文件或 Git 竞争。并发场景下，只读角色建议使用临时工作区配合沙箱只读白名单 `env.paths([(repo, False)])`，多写手建议分配独立目录或各自的 `git worktree`。
- **数据根目录常量只在启动期设置**：`EnvConfigBuilder.home()` 修改的是进程级类常量，应在程序初始化时设置一次，不要在多线程并发构建期间动态切换。

### 协同停机与可重试关闭

协调者可以跨线程请求 `agent.cancel()`，但**不能在运行中直接调用 `agent.close()`**。等 `result.join()` 返回再退出 `with`。一个子代理结束、一个 CLI 服务停止，都不足以说明整个任务已经结束。

正常使用推荐一律配合 `with Agent(builder) as agent:`，退出代码块时自动关闭且不吞业务异常。如果 `close()` 中途某项资源释放失败（例如临时目录被外部进程占住），异常会向外抛出，已释放的资源不会重复处理，禁止发起新任务，问题解除后可以再次调用 `agent.close()` 重试。全部释放完成后，再次调用 `close()` 幂等。

---

上一篇：[01. 配置与模型发现](01-configuration.md) ｜ 下一篇：[03. 工作区、环境变量与沙箱](03-isolation.md)
