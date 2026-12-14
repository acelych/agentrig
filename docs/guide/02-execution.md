# 02. 执行、流式输出与取消

> 完整签名与行为细则见手册：[03. 运行时与执行设施](reference/03-runtime.md)。

让 Agent 顺利跑完一次简单对话并不难，真正容易出事故的通常是三件事：需要实时看进度时要不要重写一套事件解析、用户中途取消时会不会留下僵尸子进程、以及某次调用参数写错了会不会把已有对话弄乱。

以一项常见的工作为例：昨天还好好的测试，今天早上一跑，连续失败了三条。起初你只想知道原因。等了两分钟，你又想看看 Agent 到底查到了哪里。如果这时才打开进度面板，还看得到最开始执行的那条命令吗？

---

## 两种执行入口

决定用哪个入口，只需要问一句：任务结束前，调用方还有没有别的事要做？

| 入口 | 何时拿到 `AgentResult` | 常见场景 |
| --- | --- | --- |
| `agent.run(ctx, prompt)` | 执行和收尾全部完成后 | 巡检脚本，跑完再生成报告 |
| `agent.arun(ctx, prompt)` | 后台工作启动后立即返回 | 命令行显示进度、网页响应停止请求、同时派出几名审查员 |

两个入口对 `prompt` 参数的接受形式完全一致，内部都经由 `Prompt.fromInput()` 规范化：

- 纯字符串 `"检查测试失败原因"`
- 二元组 `(content, files)`，附带本轮要读的文件路径
- 三元组 `(content, files, skills)`，再指定本轮要引用的技能名
- 显式构造的 `Prompt(...)` 对象

### 同步等待：`run`

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Status

with Agent(AgentConfigBuilder.default()) as agent:
    ctx = AgentContext()
    result = agent.run(ctx, "运行测试并总结失败原因")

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

### 后台执行：`arun`

把巡检脚本接到终端上，想多看一眼 Agent 做过哪些操作，换成下面的写法即可。后续示例假定 `agent` 仍在 `with` 作用域内。

```python
from agentrig import Answer, Reasoning, ToolCall

result = agent.arun(ctx, "定位并修复失败的单元测试")
for item in result.getTurnsIter():
    if isinstance(item, Reasoning):
        print(f"[思考:{item.state.value}] {item.content or ''}")
    elif isinstance(item, ToolCall):
        print(f"[工具] {type(item).__name__} -> {item.status.name}")
    elif isinstance(item, Answer):
        print(f"[回复] {item.content}")

print(f"[结束] {result.status.name}，新增记录 {len(result.turns)} 条")
```

`arun` 是普通方法，调用时就开始工作，不需要 `await`。循环里收到的每一条记录和 `ctx.turns` 中保存的是同一个对象。交付单位是完整的交互记录，输入也在其中，所以记录数通常比你看到的回复条数多。

现在可以回答开头的问题了。进度面板随时可以再取一个 `result.getTurnsIter()`，从本轮第一条记录读起，追上进度后再等下一条。终端原来的迭代器不受影响。即使两边都没打开，Agent 也照常工作。

`getTurnsIter()` 等到首条有效输出后，先交付你提交的 `Prompt`，再交付输出。Native 在模型响应和工具结果可用时逐步交付。OpenCode 需要核验最终导出，才能把普通回答、压缩摘要和内部续跑提示分开。窗口里暂时没有新行，不能据此判断进程卡住了。

### 主代理在等谁？

有时终端上最后一句是“我会分别检查夹具和数据库连接”，接着很久没有新回复。主代理可能正在等两份子任务回执。要画一张会话进度表，可以观察事件：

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

如果你关心的是模型刚提交的第几条结构化答案，例如三道计算题已经答了几题，用 `result.getClitsIter("calculator")` 即可。它只交付工具接受的 JSON，详见[自定义 CLI 工具](06-clitool.md)。

---

## 中途取消任务

用户关掉进度面板，和用户点击“停止任务”，通常是两个按钮。前者只需要退出显示循环；后者需要 `agent.cancel()`。否则面板虽然消失了，测试还会接着跑。

### 看到第一条失败记录就停止

```python
from agentrig import Status, ToolCall

result = agent.arun(ctx, "逐个排查失败的测试")
stopping = False
for item in result.getTurnsIter():
    if not stopping and isinstance(item, ToolCall) and item.status is Status.FAILED:
        stopping = True
        agent.cancel()

print("收尾完成：", result.status.name)
```

这里刻意没有 `break`。取消请求发出时，工具可能已经写完文件，或者会话恰好正常结束。把主记录读完，才能知道最后留住了哪些工作。若产品延迟交付，看到失败记录时工作可能早已完成；需要立即响应停止按钮时，应直接从控制线程请求取消。

### 在 `asyncio` 服务里设置业务时限

`arun` 很快就会返回，可普通 `for` 仍会在没有新记录时等待。把等待工作交给线程，事件循环才能继续服务其他连接。下面的巡检最多愿意等 30 秒，超时后请求取消，并给已经启动的工作留出收尾时间：

```python
import asyncio
from agentrig import Agent, AgentConfigBuilder, AgentContext

async def run_with_budget():
    ctx = AgentContext()
    with Agent(AgentConfigBuilder.default()) as agent:
        result = agent.arun(ctx, "分析整个仓库的测试覆盖情况")
        done = asyncio.create_task(asyncio.to_thread(list, result.getTurnsIter()))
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

30 秒是上层决定何时停止等待正常结果的时限，实际返回还要等进程和在途回调结束。单纯取消一个等待中的协程不会自动终止后台 Agent。若只需等待且不想额外收集列表，可以用 `collections.deque` 的 `maxlen=0` 消费迭代器。

取消本身不会让 `Agent` 报废。下一次调用开始时，内部会自动重置取消标记。若 CLI 服务清理失败，原 Agent 要先重试关闭；需要继续排查时，可以把已经释放的上下文交给新的 Agent。

---

## 失败边界与上下文一致性

参数类型不对、`prompt.id` 重复或上下文正被占用时，调用直接抛异常，历史不变。执行开始后，看本轮有没有产生有效的主会话输出：

- **没有输出**：例如投影时发现日志文件缺失，或在第一条输出前取消。收尾后 `result.turns` 为空，`ctx.turns` 与调用前相同，可以修正问题后复用原 Prompt。
- **已有输出**：即使只有一条工具调用或推理记录，之后就失败或取消，`ctx.turns` 和 `result.turns` 也会保留本轮 Prompt 与已交付的记录。重试前先核对已完成的工作，新请求使用新的 Prompt ID。

想让一次尝试只在成功后成为后续工作的起点，可以显式分支：

```python
from agentrig import Status

trial = ctx.fork()
result = agent.run(trial, "分析失败日志，提出修复建议")
if result.status is Status.SUCCEEDED:
    ctx = trial
```

`trial` 有独立的会话身份。分支只隔离上下文，工作区文件和外部工具的副作用仍然存在。

---

## 多 Agent 并发协作与关闭

AgentRig 不内置多 Agent 编排引擎。消息总线、任务状态机与路由归上层应用。先想清楚几个 Agent 是要接着上一段对话往下做，还是各自从同一个起点出发。

### 三种常见的多 Agent 协作方式

1. **串行接力，共享同一上下文**：当任务分阶段推进（例如审查员先读代码并指出问题，修复员接着在同一段对话里修改），两个 `Agent` 按顺序共享同一个 `AgentContext` 即可。前一个调用结束后自动释放 `ctx.lock`，下一个 `Agent` 可以立刻接手。

2. **从同一历史分叉，并行探索**：如果已经积累了一段背景分析，想让两名审查员独立给出判断，先 `fork()`。两个分支各有自己的 `id`、`revision = 0` 和新的 `lock`。下面先发出两份任务，再按顺序读结果；读第一份时，第二名审查员已经在工作。

   ```python
   from agentrig import Agent, AgentConfigBuilder

   def compare_approaches(base_builder, base_ctx):
       a, b = base_ctx.fork(), base_ctx.fork()
       with Agent(AgentConfigBuilder(base_builder)) as first, Agent(AgentConfigBuilder(base_builder)) as second:
           left = first.arun(a, "只读检查：三个测试是否共用同一个夹具？")
           right = second.run(b, "只读检查：三个测试是否复用了同一条连接？")
           for _ in left.getTurnsIter():
               pass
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

协调者可以跨线程请求 `agent.cancel()`，但**不能在运行中直接调用 `agent.close()`**。先发出取消请求，读完主会话的 `getTurnsIter()` 或等到主终态，再退出 `with`。一个子代理结束、一个 CLI 服务停止，都不足以说明整个任务已经结束。

正常使用推荐一律配合 `with Agent(builder) as agent:`，退出代码块时自动关闭且不吞业务异常。如果 `close()` 中途某项资源释放失败（例如临时目录被外部进程占住），异常会向外抛出，已释放的资源不会重复处理，禁止发起新任务，问题解除后可以再次调用 `agent.close()` 重试。全部释放完成后，再次调用 `close()` 幂等。

---

上一篇：[01. 配置与模型发现](01-configuration.md) ｜ 下一篇：[03. 工作区、环境变量与沙箱](03-isolation.md)
