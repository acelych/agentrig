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
from contextlib import closing
from agentrig import AgentResult, Answer, Reasoning, ToolCall

with closing(agent.stream(ctx, "定位并修复失败的单元测试")) as stream:
    for item in stream:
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

### 异步调用与异步流式：`arun` 与 `astream`

```python
from contextlib import aclosing
from agentrig import AgentResult, ToolCall

async def inspect_repo(agent, ctx):
    summary = await agent.arun(ctx, "先通读 README 与目录结构")
    if not summary.complete:
        return summary

    async with aclosing(agent.astream(ctx, "逐项检查并发隐患")) as stream:
        async for item in stream:
            if isinstance(item, ToolCall):
                print("实时工具:", type(item).__name__, item.status.value)
            elif isinstance(item, AgentResult):
                return item
```

当异步调用被取消时，终止子进程（先发 `SIGTERM`，等待宽限后再发 `SIGKILL`）与回收工作线程都会在后台线程里完成，不会把 `asyncio` 事件循环卡死。

---

## 中途取消任务的两种方式

如果一个任务跑得太久，或者前端用户点了停止，有两种方式可以打断它，区别在于你是否还需要拿到最终的 `AgentResult`。

| 做法 | 具体写法 | 会不会收到末尾 `AgentResult` | 适用场景 |
| --- | --- | --- | --- |
| 请求取消并把流读完 | 在另一线程调用 `agent.cancel()`，原循环继续消费到结束 | 会。通常为 `CANCELLED`；若取消前已刚好结束则为 `SUCCEEDED` | 需要拿到权威终态和本次新增的轮次清单 |
| 直接关闭流或取消协程 | 在 `closing` / `aclosing` 内提前 `break`，或取消异步 `Task` | 不会。但底层同样会终止子进程并释放运行锁 | 调用方已经放弃结果，例如 HTTP 连接断开 |

> [!IMPORTANT]
> 单纯写一个 `break` 并不保证 Python 立刻关闭生成器。只要存在提前跳出循环的可能，都应当把流包在 `contextlib.closing(agent.stream(...))` 或 `contextlib.aclosing(agent.astream(...))` 里，避免子进程继续在后台运行并占住运行锁。

取消一次运行不会让 `Agent` 报废。下一次调用开始时，内部会自动重置取消标记，你可以立刻在同一个工作区里发起下一轮任务。

---

## 失败以后，对话历史还干净吗

失败发生的时机不同，对 `ctx.turns` 的影响也完全不同。AgentRig 把边界划在“是否真正开始执行”这一瞬间：

1. **启动前的校验与转换失败**
   - 包括参数类型错、重复的 `prompt.id`、重叠运行（这些直接抛异常），以及准备输入时的失败，例如 `Prompt.files` 里写错了一个文件路径、`Prompt.skills` 引用了不存在的技能名，或者当前产品不支持某类历史记录而返回 `UNSUPPORTED`。
   - 此时本轮 `Prompt` 还没有写进 `ctx.turns`。失败后 `ctx.turns` 保持原样，不会留下脏数据；你可以修正路径或者换另一个产品直接重试。

2. **进入执行后的失败或取消**
   - 一旦输入转换完成并正式开始执行，本轮 `Prompt` 会先写入 `ctx.turns`。
   - 之后无论遇到网络断开、命令报错还是中途取消，本轮 `Prompt` 以及已经完成的思考、工具调用都会留在 `ctx.turns` 里，通过 `result.added_turn_ids` 可以准确找出来。

---

## 实例的并发与关闭

单个 `Agent` 实例只支持串行执行。如果一次调用还在运行，此时再发起新的 `run`/`stream`、查询 `tokenUsage()` 或者调用 `close()`，都会直接抛出 `RuntimeError`。需要并行跑多个任务时，应当从同一份蓝图派生出多个独立的 `Agent` 实例。

正常使用推荐一律配合 `with Agent(builder) as agent:`。如果退出时某项资源清理失败（例如某个临时目录被外部进程锁住），异常会向外抛出，已经释放的资源不会重复处理；问题解除后可以再次调用 `agent.close()` 重试。全部清理完成后，再调 `close()` 没有任何副作用。

---

上一篇：[01. 配置与模型发现](01-configuration.md) ｜ 下一篇：[03. 工作区、环境变量与沙箱](03-isolation.md)
