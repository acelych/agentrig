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

| 你的程序要知道什么？ | 读取哪里？ | 什么时候读完？ |
| --- | --- | --- |
| 助手执行过哪些命令，回答了什么？ | `result.getEventIter()`，从 `event.turn` 取原记录 | 主终态交付后 |
| 自己的工具收到了哪些有效提交？ | `result.getClitsIter(name)`，每次得到一份提交的 JSON 值 | 该工具停止且读完已接收的值后 |
| 截至现在，某个会话交付了哪些记录？ | `result.getTurns(session_id)`，省略编号读主会话 | 立即返回当前列表 |

例如[评测器](../../README.md)接收的是候选编号，返回给模型的是成绩。要让调度器实时拿到成绩，回调可以写入应用提供的队列。无需从对话中提取数字。

两个入口接受相同的 `prompt`：

- 纯字符串 `"检查测试失败原因"`
- 有序列表 `[Path("report.pdf"), "核对报告", {"review"}]`，按位置提供文件、指令和已登记的技能集合
- 显式构造的 `Prompt(...)` 对象

图片和 PDF 要用 `Path`，字符串只表示正文。Native 支持交错图文；OpenCode 当前轮请把附件放在文字前。模型明确拒绝时，`result.status` 为 `UNSUPPORTED_IMAGE` 或 `UNSUPPORTED_PDF`，两者的 `base()` 都是 `UNSUPPORTED`。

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
        for turn in result.getTurns():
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
    for event in result.getEventIter():
        if event.session_id is not None:
            continue
        item = event.turn
        if isinstance(item, BashToolCall):
            print(f"[命令] {item.command} -> {item.exit_code}")
        elif isinstance(item, ToolCall):
            print(f"[工具] {type(item).__name__} -> {item.status.name}")
        elif isinstance(item, Answer):
            print(f"[回复] {item.content}")

print(f"[结束] {result.status.name}，主会话新增 {len(result.getTurns())} 条记录")
```

现在可以回答开头的问题了。只要那条命令已经交付，即使面板晚开两分钟，也能从对应的 `event.turn` 读到它。每位读者都有自己的进度，追上后等待新事件。主会话收尾后，循环读完最后一条事件就自动退出。

**不用再发一次请求。** 退出上面的 `with` 后，再遍历一次事件，核对面板与本轮历史拿到的是同一批对象：

```python
replay = [e.turn for e in result.getEventIter()
          if e.session_id is None and e.turn is not None]
assert all(a is b for a, b in zip(replay, result.getTurns(), strict=True))
```

首条有效输出到达时，你会先读到一条带 `Prompt` 的更新，再读到带输出的更新。Native 在模型响应和工具结果可用时逐步交付。OpenCode 需要核验最终导出，才能把普通回答、压缩摘要和内部续跑提示分开。窗口里暂时没有新行，不能据此判断进程卡住了。

### 哪个会话有了新记录？

如果检查夹具和数据库连接的工作分给了不同子代理，你可以在 `arun` 返回后用下面的循环替换上例的主记录循环。事件告诉你哪份记录有更新；产品能否在运行中交付子会话，取决于何时能核验它们。例如 OpenCode 通常要等到导出时才有这些记录。

```python
for event in result.getEventIter():
    source = event.session_id or "主会话"
    when = event.timestamp.isoformat()
    if event.turn is None:
        print(when, source, event.status.name)
    else:
        print(when, source, type(event.turn).__name__, event.turn.id)
```

子代理 A 查完连接池后，主代理又请它查泄漏。面板上可以先看到 A 的 `SUCCEEDED`，后来又看到 A 的 `RUNNING`。前一次成功只结束那次调用，循环继续。`result.getTurns(session_id)` 能取到 A 在本轮交付的全部记录；不传 ID 就只取主会话。

`timestamp` 是事件交付时的 UTC 时间。OpenCode 可能一次导出两次调用的记录，面板上两条事件的时间接近，不能用差值估算查泄漏花了多久。按收到的顺序显示即可。

如果你关心的是三道计算题已经答了几题，[乘法示例](../../examples/clitool_multiplication.py) 登记的工具名是 `multiply`。用 `result.getClitsIter("multiply")` 可以逐条读取工具接受的 JSON。工具停止后仍要等主会话收尾，详见[自定义 CLI 工具](06-clitool.md)。

---

## 中途取消任务

关掉面板会停止显示，点击“停止任务”才需要 `agent.cancel()`。即使面板已经关闭，管理任务的一方仍需等到主会话收尾才能退出 `with`。

### 看到第一条失败记录就停止

```python
from agentrig import Agent, AgentContext, Status, ToolCall

with Agent(builder) as agent:
    result = agent.arun(AgentContext(), "逐个排查失败的测试")
    for event in result.getEventIter():
        item = event.turn
        if isinstance(item, ToolCall) and item.status.base() is Status.FAILED:
            agent.cancel()
            break
    result.join()

print("收尾完成：", result.status.name)
```

`cancel()` 请求停止，`break` 关掉面板，`join()` 等收尾。上例遇到主会话或子会话的工具失败都会请求取消。停止显示后交付的记录仍能在 `result.events` 里看到。若产品到最后才交付记录，看到失败时任务可能已经结束；要响应停止按钮，可以从控制线程直接调用 `agent.cancel()`。

`agent.cancel()` 请求停止的是调用时正在执行的任务。假设第一轮查日志，第二轮修代码。`first.join()` 返回时，查日志已经结束，但用户在第一张卡片上点的“停止”可能还在排队。

让应用把同一个 Agent 的启动和停止请求放进同一条队列，串行处理。每次启动成功后记下当前任务编号，收尾后清掉。处理停止请求时，只有按钮携带的任务编号与当前编号一致才调用 `agent.cancel()`。这样即使第一张卡片的点击在第二轮才送达，也不会打断修代码。核对编号和调用 `cancel()` 之间不能插入下一轮启动。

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

- **没有输出**：例如投影时发现日志文件缺失，或在第一条输出前取消。收尾后 `result.getTurns()` 为空，`ctx.turns` 与调用前相同，可以修正问题后复用原 Prompt。
- **已有输出**：即使只有一条工具调用或推理记录，之后就失败或取消，`ctx.turns` 和 `result.getTurns()` 也能看到本轮 Prompt 与已交付的记录。重试前先核对已完成的工作，新请求使用新的 Prompt ID。

例如 Native 在回答被截断时可能已经交付了部分 `Answer`。下一轮会把这段文字作为历史回答交给模型。要判断回答是否完整，还得看当轮的 `result.status`。保存 `ctx` 只保存会话内容，需要事后核对失败原因时请同时记录当轮状态。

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
       return "\n".join(t.content for t in result.getTurns() if isinstance(t, Answer))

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

- **单个 `Agent` 实例严格串行**：运行中再次调用 `run`、`arun` 或 `close()` 都会立即抛出 `RuntimeError`。工作区复制由 `agent.cfg.env.copyWorkspace()` 管理；需要并行跑多个任务时，必须创建多个独立的 `Agent` 实例。
- **同一个 `AgentContext` 不可并发运行**：`AgentContext` 公开了实例锁 `ctx.lock`（`threading.Lock`）。如果两个并发 `Agent` 同时传入同一个 `ctx`，后发起者会立刻抛出 `RuntimeError`。外部读写、保存同一个实例时也应协调占用。
- **多个 `Agent` 指向同一显式工作区时无文件锁保护**：如果多个写手同时修改同一个宿主机目录，彼此会产生文件或 Git 竞争。并发场景下，只读角色建议使用临时工作区配合沙箱只读白名单 `env.paths([(repo, False)])`，多写手建议分配独立目录或各自的 `git worktree`。
- **数据根目录常量只在启动期设置**：`EnvConfigBuilder.home()` 修改的是进程级类常量，应在程序初始化时设置一次，不要在多线程并发构建期间动态切换。

### 协同停机与可重试关闭

协调者可以跨线程请求 `agent.cancel()`，但**不能在运行中直接调用 `agent.close()`**。等 `result.join()` 返回再退出 `with`。一个子代理结束、一个 CLI 服务停止，都不足以说明整个任务已经结束。

正常使用推荐一律配合 `with Agent(builder) as agent:`，退出代码块时自动关闭且不吞业务异常。如果 `close()` 中途某项资源释放失败（例如临时目录被外部进程占住），异常会向外抛出，已释放的资源不会重复处理，禁止发起新任务，问题解除后可以再次调用 `agent.close()` 重试。全部释放完成后，再次调用 `close()` 幂等。

---

**下一步**：两个助手都说“测试通过”时，怎样分别验证它们交付的版本？用[第 03 章](03-isolation.md)的独立工作区和 `agent.exe` 运行自己的验收命令。

上一篇：[01. 配置与模型发现](01-configuration.md) ｜ 下一篇：[03. 工作区、环境变量与沙箱](03-isolation.md)
