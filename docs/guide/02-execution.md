# 02. 运行、观察和取消

需要最终结果时用 `run`。需要边执行边观察时用 `arun`。两者参数相同，都返回 `AgentResult`，后者立即返回，不是协程。`arun` 的迭代器是阻塞式的，在事件循环中请把阻塞消费放在工作线程。

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Status

ctx = AgentContext()
with Agent(AgentConfigBuilder.default()) as agent:
    result = agent.arun(ctx, '分析入口模块')
    for turn in result.getTurnsIter():
        if isinstance(turn, Answer):
            print(turn.content)
    if result.status is Status.SUCCEEDED:
        followup = agent.run(ctx, '列出入口依赖')
        print(followup.status.name)
```

`getTurnsIter()` 只读本轮记录，包含实际追加的输入。它读完最后一项并等本轮收尾后结束。Native 按响应、工具反馈交付；OpenCode 在 export 后交付，不保证实时输出。没有人读取时任务也会推进。要中止工作，调用 `agent.cancel()` 并等待收尾，不能用 `break` 代替取消。取消前已核验的记录仍在，零输出时不追加输入。

## 观察整个代理树

下例替代上面的观测循环。每个读者独立从第一项读取，取出事件不删除它。

```python
for status, session_id in result.getEventIter():
    if session_id is not None:
        print(session_id, status.name, len(result.subagent_ctxs[session_id].turns))
    elif status not in (Status.PENDING, Status.RUNNING, Status.UPDATED):
        break
```

`getEventIter()` 到达当前末尾就等待，**不会因为终态而自动退出**。只需回看已有事件时用 `for status, sid in result.events`。`events` 只记录通知顺序，不是上下文快照。子会话终止不代表主任务结束。详见[结果手册](reference/03-runtime.md)。

## 从旧版本迁移

旧的 `stream` 和 `astream` 改为 `arun` 后使用结果迭代器。不要再 `await agent.arun(...)`。通过 `result.status` 判断执行结果，读取 `Answer.content` 取得正文，使用 `len(result.turns)` 获取本轮记录数。`result.clits` 按名称保存[工具结果](06-clitool.md)。
