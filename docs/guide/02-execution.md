# 02. 执行、流式输出与取消

> 完整签名与行为细则见手册：[03. 运行时与执行设施](reference/03-runtime.md)。

让 Agent 顺利跑完一次简单对话并不难，真正容易出事故的通常是三件事：需要实时看进度时要不要重写一套事件解析、用户中途取消时会不会留下僵尸子进程、以及某次调用参数写错了会不会把已有对话弄乱。

AgentRig 用四套接口和一条明确的失败边界处理这三件事。

---

## 四种执行入口

根据你的程序是同步脚本还是异步服务、需要等最终答案还是要实时输出，选择下面四者之一：

| 入口 | 执行方式 | 产出内容 | 常见场景 |
| --- | --- | --- | --- |
| `agent.run(ctx, prompt)` | 同步阻塞 | `AgentResult` | 批处理脚本，只关心最终结果 |
| `agent.stream(ctx, prompt)` | 同步流式 | `Iterator[TurnContext \| AgentResult]` | 命令行实时打印思考、工具进度与回复 |
| `await agent.arun(ctx, prompt)` | 异步等待 | `AgentResult` | 在 `asyncio` 中同时调度多个独立 `Agent` |
| `agent.astream(ctx, prompt)` | 异步流式 | `AsyncIterator[TurnContext \| AgentResult]` | Web SSE 或 WebSocket 实时推送 |

四个入口对 `prompt` 参数的接受形式完全一致，内部都经由 `Prompt.fromInput()` 规范化：

- 纯字符串 `"检查测试失败原因"`
- 二元组 `(content, files)`，附带本轮要读的文件路径
- 三元组 `(content, files, skills)`，再指定本轮要启用的技能名
- 显式构造的 `Prompt(...)` 对象

### 同步等待：`run`

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext, AgentResultStatus

with Agent(AgentConfigBuilder.default()) as agent:
    ctx = AgentContext()
    result = agent.run(ctx, "运行测试并总结失败原因")

    if result.complete:
        print(result.text)
    elif result.status is AgentResultStatus.UNSUPPORTED:
        print("当前产品无法表达这份上下文:", result.error)
    else:
        print(f"未完成 ({result.status.value}): {result.error}")
```

`result.complete` 等价于 `result.status is AgentResultStatus.SUCCEEDED`。它反映的是模型会话是否真正走到了合法的完成状态，而不是底层的子进程退出码是不是 `0`。哪怕进程正常退出，只要响应被长度截断、格式畸形或者存在未收尾的工具调用，状态依然会记为 `FAILED`。

### 同步流式：`stream`

许多库会为流式输出单独设计一套事件类，结果你在流式渲染和历史回放里要写两份相似的判断代码。AgentRig 没有额外造事件类。

每当模型产出一个完整的 `Reasoning`、`ToolCall` 或 `Answer`，`Agent` 会先把它追加到 `ctx.turns`，再立刻通过 `stream()` 把这个 `TurnContext` 对象交给你；流的最后一项一定是本次运行的 `AgentResult`。

```python
from agentrig import AgentResult, Answer, Reasoning, ToolCall

for item in agent.stream(ctx, "定位并修复失败的单元测试"):
    if isinstance(item, Reasoning):
        print(f"[思考:{item.state.value}] {item.content or ''}")
    elif isinstance(item, ToolCall):
        print(f"[工具] {type(item).__name__} -> {item.status.value}")
    elif isinstance(item, Answer):
        print(f"[回复] {item.content}")
    elif isinstance(item, AgentResult):
        print(f"[结束] status={item.status.value}, 新增轮次={item.turns}")
```

你在循环里收到的每一个 `TurnContext`，和 `ctx.turns` 中保存的是同一个对象引用。而且写入动作始终发生在调用方线程，不会出现后台线程一边写 `ctx.turns`、主线程一边读的并发冲突。

注意 `stream()` 返回的是标准 Python 生成器，本身不支持 `with agent.stream(...)`。如果你会把循环完整跑完，直接像上面这样 `for` 就足够；只有可能在中途 `break` 提前退出时，才需要配合 `contextlib.closing`，详见下文“中途取消任务的两种方式”。

### 异步等待与流式：`arun` 与 `astream`

当程序本身跑在 `asyncio` 里（如 Web 服务、聊天机器人），或者你想同时派几个 Agent 分别处理不同模块时，同步 `run` 会阻塞事件循环，这时改用 `arun` 和 `astream`。它们的入参、返回值与同步版本一一对应，只是在 `async def` 中配合 `await` 和 `async for` 使用，`Agent` 本身仍用普通的 `with Agent(builder) as agent:` 管理生命周期：

```python
import asyncio
from agentrig import Agent, AgentConfigBuilder, AgentContext, AgentResult, ToolCall

async def inspect_repo():
    builder = AgentConfigBuilder.default()
    ctx = AgentContext()

    with Agent(builder) as agent:
        summary = await agent.arun(ctx, "先通读 README 与目录结构")
        if not summary.complete:
            return summary

        async for item in agent.astream(ctx, "逐项检查并发隐患"):
            if isinstance(item, ToolCall):
                print("实时工具:", type(item).__name__, item.status.value)
            elif isinstance(item, AgentResult):
                return item

result = asyncio.run(inspect_repo())
```

异步最常见的用法是并发调度多个任务。由于单个 `Agent` 实例不支持重叠执行，不要把同一个 `agent` 同时传给多个 `asyncio.gather` 任务（后发起的调用会抛出 `RuntimeError`），而应当从同一份 `AgentConfigBuilder` 创建多个独立的 `Agent` 和 `AgentContext`，各自持有自己的运行锁与临时工作区，互不干扰：

```python
import asyncio
from agentrig import Agent, AgentConfigBuilder, AgentContext

async def run_one(base_builder: AgentConfigBuilder, task: str):
    builder = AgentConfigBuilder(base_builder)
    ctx = AgentContext()
    with Agent(builder) as agent:
        result = await agent.arun(ctx, task)
        return task, result

async def main():
    base = AgentConfigBuilder.default()
    tasks = [
        "检查 agentrig/agent.py 的锁与关闭逻辑",
        "检查 agentrig/exec/execution.py 的沙箱挂载边界",
        "检查 agentrig/utils/context.py 的序列化校验",
    ]
    results = await asyncio.gather(*(run_one(base, t) for t in tasks))
    for task, res in results:
        print(f"{task} -> {res.status.value}")

asyncio.run(main())
```

---

## 中途取消任务的两种方式

如果一个任务跑得太久，或者用户主动点了停止，有两种方式可以打断它，区别在于你是否还需要拿到末尾的 `AgentResult`。

| 做法 | 具体写法 | 会不会收到末尾 `AgentResult` | 适用场景 |
| --- | --- | --- | --- |
| 请求取消并把流读完 | 在另一线程或协程调用 `agent.cancel()`，原循环继续消费到结束 | 会。通常为 `CANCELLED`；若取消前已刚好结束则为 `SUCCEEDED` | 需要拿到终态和本次新增的轮次清单 |
| 直接关闭流或取消协程 | 在 `closing` / `aclosing` 内提前 `break`，或取消异步 `Task` | 不会。但底层同样会终止子进程并释放运行锁 | 调用方已经放弃结果，例如 HTTP 连接断开或上层超时 |

当存在提前 `break` 的逻辑时，用标准库的 `contextlib.closing`（同步）或 `contextlib.aclosing`（异步）包住生成器，保证跳出代码块时立刻关闭流并回收子进程：

```python
from contextlib import aclosing, closing
from agentrig import ToolCall

# 同步流提前退出
with closing(agent.stream(ctx, "运行全量测试并逐项排查")) as stream:
    for item in stream:
        if isinstance(item, ToolCall) and item.status.value == "failed":
            break  # 退出 with 时立刻关闭生成器、终止子进程并释放锁

# 异步流提前退出
async def stop_on_first_failure(agent, ctx):
    async with aclosing(agent.astream(ctx, "运行全量测试并逐项排查")) as stream:
        async for item in stream:
            if isinstance(item, ToolCall) and item.status.value == "failed":
                break
```

在 `asyncio` 中，也可以直接取消正在运行 `arun` 或 `astream` 的协程任务（例如配合 `asyncio.wait_for` 设置业务时限）：

```python
import asyncio
from agentrig import Agent, AgentConfigBuilder, AgentContext

async def run_with_budget():
    ctx = AgentContext()
    with Agent(AgentConfigBuilder.default()) as agent:
        task = asyncio.create_task(agent.arun(ctx, "分析整个仓库的测试覆盖情况"))
        try:
            return await asyncio.wait_for(task, timeout=30)
        except TimeoutError:
            # wait_for 超时后会自动取消 task；Agent 内部会安全终止子进程并释放锁
            print(f"已超时中止，当前上下文已保留 {len(ctx.turns)} 条记录")
            return None
```

异步取消时，底层终止子进程（先发 `SIGTERM`，等待宽限后再发 `SIGKILL`）以及等待工作线程退出，都会卸载到后台线程完成，不会阻塞事件循环，同一进程里的其他协程可以继续正常响应。

> [!IMPORTANT]
> 单纯写一个 `break` 并不保证 Python 立刻关闭生成器。只要存在提前跳出循环的可能，都应当包在 `closing(...)` 或 `aclosing(...)` 中，避免子进程继续在后台运行并占住运行锁。

取消一次运行不会让 `Agent` 报废。下一次调用开始时，内部会自动重置取消标记，你可以立刻在同一个工作区里发起下一轮任务。

---

## 失败边界与上下文一致性

失败发生的时机不同，对 `ctx.turns` 的影响也完全不同。AgentRig 把边界划在“是否收到首个有效输出轮次”这一瞬间：

1. **启动前失败，或进入执行后零有效输出即失败／取消**
   - 包括参数类型错、重复的 `prompt.id`、重叠运行（这些直接抛异常），准备输入时的失败（例如 `Prompt.files` 路径缺失、`Prompt.skills` 未注册，或当前产品不支持某类历史记录而返回 `UNSUPPORTED`），以及进入执行后在收到任何有效输出 `TurnContext` 之前就发生网络错误或取消。
   - 此时本轮 `Prompt` 还没有写进 `ctx.turns`（`result.added_turn_ids == ()`）。失败后 `ctx.turns` 保持原样，不会留下孤儿 `Prompt`；你可以修正问题后直接重试。

2. **产生至少一条有效输出后的失败或取消**
   - 当首个有效输出 `TurnContext` 到达调用方线程时，系统会先追加本轮 `Prompt`，再追加并产出该轮次。
   - 之后无论遇到网络断开、命令报错还是中途取消，本轮 `Prompt` 以及已经提交的思考、工具调用和答复都会留在 `ctx.turns` 里，通过 `result.added_turn_ids` 可以准确找出来。

---

## 多 Agent 并发协作与关闭

AgentRig 不内置多 Agent 编排引擎（消息总线、任务状态机与路由归上层应用），但通过明确的锁与所有权边界，让你可以直接用标准 `asyncio` 搭出可靠的多 Agent 协作。

### 三种常见的多 Agent 协作方式

1. **串行接力，共享同一上下文**：当任务分阶段推进（例如审查员先读代码并指出问题，修复员接着在同一段对话里修改），两个 `Agent` 按顺序共享同一个 `AgentContext` 即可。前一个调用结束后自动释放 `ctx.lock`，下一个 `Agent` 可以立刻接手。

2. **从同一历史分叉，并行探索**：如果你已经用 `AgentContext` 积累了一段背景分析，接下来想让两个 `Agent` 各自尝试不同方案，调用 `ctx.fork()` 派生独立分支。`fork()` 会深拷贝 `persist` 与 `turns`，同时生成新的 `id`、`revision = 0` 与全新的 `lock`，两个分支可以安全并发运行并各自独立落盘，互不冲突：

   ```python
   import asyncio
   from agentrig import Agent, AgentConfigBuilder, AgentContext

   async def compare_approaches(base_builder: AgentConfigBuilder, base_ctx: AgentContext):
       branch_a = base_ctx.fork()
       branch_b = base_ctx.fork()

       async def run_branch(ctx: AgentContext, prompt: str):
           with Agent(AgentConfigBuilder(base_builder)) as agent:
               return await agent.arun(ctx, prompt)

       return await asyncio.gather(
           run_branch(branch_a, "按方案 A 重构并跑单测"),
           run_branch(branch_b, "按方案 B 重构并跑单测"),
       )
   ```

3. **各自持有独立上下文，通过队列互发消息**：当两个 `Agent` 需要同时存活并多轮来回交互（例如实现者与评审者循环对答）时，各自持有独立的 `Agent` 与 `AgentContext`，由上层协程通过 `asyncio.Queue` 传递本轮结论即可：

   ```python
   import asyncio
   from agentrig import Agent, AgentConfigBuilder, AgentContext

   async def review_loop(base: AgentConfigBuilder):
       coder_ctx, reviewer_ctx = AgentContext(), AgentContext()
       to_reviewer: asyncio.Queue[str] = asyncio.Queue()
       to_coder: asyncio.Queue[str] = asyncio.Queue()

       with Agent(AgentConfigBuilder(base)) as coder, Agent(AgentConfigBuilder(base)) as reviewer:
           await to_coder.put("实现一个纯标准库的 TTL 缓存并附带单测")

           for _ in range(3):
               task = await to_coder.get()
               draft = await coder.arun(coder_ctx, task)
               await to_reviewer.put(draft.text)

               feedback = await reviewer.arun(reviewer_ctx, await to_reviewer.get())
               if "APPROVED" in feedback.text:
                   return draft, feedback
               await to_coder.put(f"请按以下评审意见修改：\n{feedback.text}")
   ```

### 并发使用时的四条边界

- **单个 `Agent` 实例严格串行**：运行中再次调用 `run`、`stream`、`arun`、`astream`、`tokenUsage()`、`copyWorkspace()` 或 `close()` 都会立即抛出 `RuntimeError`。需要并行跑多个任务时，必须创建多个独立的 `Agent` 实例。
- **同一个 `AgentContext` 不可并发运行**：`AgentContext` 公开了实例锁 `ctx.lock`（`threading.Lock`）。`Agent` 在执行期间会以非阻塞方式持有 `ctx.lock`；如果两个并发 `Agent` 同时传入同一个 `ctx`，后发起者会立刻抛出 `RuntimeError`，不会静默交叉改写 `ctx.turns`。外部多线程或协程读写、保存同一个 `ctx` 时，也可以直接复用 `ctx.lock` 做协同。
- **多个 `Agent` 指向同一显式工作区时无文件锁保护**：如果多个写手同时修改同一个宿主机目录，彼此会产生文件或 Git 竞争。并发场景下，只读角色建议使用临时工作区配合只读白名单 `env.paths([(repo, False)])`，多写手建议分配独立目录或各自的 `git worktree`。
- **数据根目录常量只在启动期设置**：`EnvConfigBuilder.home()` 修改的是进程级类常量，应在程序初始化时设置一次，不要在多线程并发构建期间动态切换。

### 协同停机与可重试关闭

协调者可以跨线程或跨协程调用 `agent.cancel()` 打断某个正在运行的 `Agent`，但**不能在运行中直接调用 `agent.close()`**（会立即抛出 `RuntimeError`）。正确的外部停机顺序是：先触发 `agent.cancel()` 或取消对应异步 `Task`，等待执行函数退出并释放 `ctx.lock` 与 `Agent` 运行锁后，再调用 `agent.close()`。

正常使用推荐一律配合 `with Agent(builder) as agent:`，退出代码块时自动关闭且不吞业务异常。如果 `close()` 中途某项资源释放失败（例如临时目录被外部进程占住），异常会向外抛出，已释放的资源不会重复处理，禁止发起新任务，问题解除后可以再次调用 `agent.close()` 重试。全部释放完成后，再次调用 `close()` 幂等。

---

上一篇：[01. 配置与模型发现](01-configuration.md) ｜ 下一篇：[03. 工作区、环境变量与沙箱](03-isolation.md)
