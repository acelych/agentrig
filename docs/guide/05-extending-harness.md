# 05. 接入新的 Harness 产品

> 完整基类签名与内置产品细节见手册：[05. Harness 扩展契约与内置产品](reference/05-harness-contracts.md)。

假设团队已有一个命令行助手 `acme`。它从标准输入接收 JSON 消息列表，输出回答，最后单独写一行 `ACME_DONE`。某次排查时，进程退出码是 0，终端却只留下半句“这三条失败都来自……”。该把这半句话写进对话吗？

`acme` 是本章假设的文本协议。它规定，只有看到完成标记，前面的正文才是一条有效回答。要接入这样的会话后端，得弄清楚谁能判定它成功。如果你只想给现有产品增加一个提交结果的工具，直接读[第 06 章](06-clitool.md)。

---

## 一轮任务经过哪些对象？

```mermaid
sequenceDiagram
    participant U as 调用方
    participant A as Agent
    participant H as AcmeHarness
    participant S as AcmeSerializer
    participant E as Execution
    participant R as AgentResult
    U->>A: arun(ctx, prompt)
    A->>A: 暂存 Prompt，创建结果并启动工作线程
    A-->>U: result
    A->>H: harness(execution, actx, result)
    H->>S: serialize(actx, workspace)
    S-->>H: 产品消息 hctx
    H->>H: run(execution, hctx, emit)
    H->>E: execute(argv, stdin)
    E-->>H: ExecutionResult
    alt 进程成功且回答完整
        H->>H: emit(reply)
        H->>S: deserialize(actx, reply)
        S-->>H: 已写入原会话的 Answer 引用
        H->>R: 交付 Prompt 和 Answer，通知读者
    else 进程失败或缺少完成标记
        H->>H: 本例没有有效输出
    end
    H-->>A: 产品 Status
    A->>A: 回收服务，无输出则移除临时输入，释放占用
    A->>R: 发布主终态
    U->>R: join()
    R-->>U: 同一个 result
```

图里只有一个 `AcmeHarness`。Agent 把它当函数调用，进入基类的 `__call__`。基类准备好消息，再调用你写的 `run`。`join()` 可以在运行中的任何时候调用；图中任务已经结束，它会立即返回。

| 问题 | 谁判断 | 看什么 |
| --- | --- | --- |
| 这条命令执行得怎样？ | `Execution` | `ExecutionResult` 中的进程状态、退出码和输出 |
| 产品完成了会话吗？ | `Harness` | 产品协议的完成条件，本例要求有正文和完成标记 |
| 这一轮可以结束了吗？ | `Agent` | 产品返回的 `Status` 和必要的收尾结果；即使产品成功，清理失败也可能使本轮失败 |

一轮会话可以执行多条命令。OpenCode 会探测版本、导入历史、运行会话、导出核验；Native 可能在请求模型和调用工具之间往返多次。只看最后一条命令的退出码，回答不了后两个问题。

---

## 先把对话交给命令行助手

把 `AcmeContext`、`AcmeSerializer`、`AcmeHarness` 和 `AcmeHarnessFactory` 的定义按顺序放在同一个模块中。`AcmeContext` 表示 `acme` 认识的消息列表。`AcmeSerializer` 在公共会话和这份列表之间转换。例子只支持文本，遇到附件或工具历史会明确拒绝。

```python
from __future__ import annotations

import json
from pathlib import Path

from agentrig import Answer, PersistContext, Prompt, Status
from agentrig.harness import (
    Harness,
    HarnessContext,
    HarnessFactory,
    HarnessSerializer,
)


class AcmeContext(HarnessContext):
    def __init__(self, messages: list[dict]):
        self.messages = messages


class AcmeSerializer(HarnessSerializer):
    def serialize(self, context, workspace: Path) -> AcmeContext:
        # 示例产品只支持系统文本、纯文本请求和回答。
        persist = context.persist
        if persist.instructions or persist.tools or persist.skills:
            raise NotImplementedError("Acme cannot represent these declarations")
        messages = []
        if persist.system is not None:
            messages.append({"role": "system", "content": persist.system})
        for turn in context.turns:
            if isinstance(turn, Prompt) and isinstance(turn.content, str):
                role = "user"
            elif isinstance(turn, Answer):
                role = "assistant"
            else:
                raise NotImplementedError("Acme supports text conversations only")
            messages.append({"role": role, "content": turn.content})
        return AcmeContext(messages)

    def deserialize(self, actx, hctx: AcmeContext):
        if not isinstance(hctx, AcmeContext):
            raise TypeError("source must be AcmeContext")
        persist, turns = None, []
        for message in hctx.messages:
            role, text = message["role"], message["content"]
            if not isinstance(text, str):
                raise ValueError("Acme requires text")
            if role == "system" and persist is None and not turns:
                persist = PersistContext(system=text)
            elif role == "user":
                turns.append(Prompt(text))
            elif role == "assistant":
                turns.append(Answer(text))
            else:
                raise NotImplementedError("Unsupported Acme message order or role")
        if persist is not None:
            actx.persist.merge(persist)
        actx.turns.extend(turns)
        return persist, turns or None

    def tokenUsage(self, context: AcmeContext, unit: str) -> int | None:
        # 拿不到准确计数时返回 None，不要用字符数估算
        return None
```

## 哪一行才算完整回答？

`hctx` 里已经有历史和刚才的问题。把它发给 `acme`，然后只把新回答交给 `emit`。如果连请求也送回去，用户的问题就会重复出现。

```python
class AcmeHarness(Harness):
    def run(self, execution, hctx: AcmeContext, emit) -> Status:
        command = execution.execute(["acme", "run"], stdin=json.dumps(hctx.messages))
        if command.status is not Status.SUCCEEDED:
            return command.status

        content, _, finish = command.stdout.rstrip("\n").rpartition("\n")
        if finish != "ACME_DONE" or not content.strip():
            return Status.FAILED

        reply = AcmeContext([{"role": "assistant", "content": content}])
        emit(reply)
        return Status.SUCCEEDED
```

回到开头那半句话：进程可以返回 `SUCCEEDED`，但缺少 `ACME_DONE`，产品会返回 `FAILED`。本例没有其他输出，所以收尾后 `result.getTurns()` 为空，原历史里也不会多出一个孤立的问题。

回答完整时，`emit(reply)` 让基类调用 `AcmeSerializer.deserialize`。读者会收到两条 `UPDATED` 事件，分别引用原来的 `Prompt` 和刚写入历史的 `Answer`。`return Status.SUCCEEDED` 则告诉 Agent，`acme` 已经正常结束。

### 同一个子代理能再次工作吗？

下面是可选的扩展思路，四行伪代码不放进上面的纯文本模块。假设助手先让 A 查连接池，再让它查泄漏。Serializer 要能把父会话收到的两份工具回执分别还原为 `SubagentToolCall`。它们共用 `session_id`，各有一个 `call_id`：

```python
emit(pool_reply, session_id=child_id)
emit(pool_receipt)  # 父代理收到第一次调用的回执
emit(leak_reply, session_id=child_id)
emit(leak_receipt)  # 同一个 A，另一个 call_id
```

`Harness` 根据每份回执的 `status` 通知读者。A 再次工作时会重新发出 `RUNNING`，内容接着写入原来的子上下文。像 OpenCode 那样先拿到父回执、再拿到一份合并的子会话导出时，只提交一次子历史，无需为了配对回执而拆分或重复发送。

## 怎样让应用选到这个产品？

`AcmeHarnessFactory` 把产品名、配置校验和对象创建放在一起。假设 `acme` 从本机 `PATH` 启动，模型由它自己管理。示例仅支持 `host` 模式，不接受额外模型或权限配置。

```python
class AcmeHarnessFactory(HarnessFactory):
    name = "acme"

    @classmethod
    def canCfgBuilderWorks(cls, builder) -> None:
        if builder.env.mode() != "host" or builder.harness.options():
            raise ValueError("Acme requires host mode and no product options")
        if builder.provider.provider() or builder.provider.model() is not None:
            raise ValueError("Acme manages its own model")

    @classmethod
    def setCfgBuilderOptions(cls, cfg_builder, default=False) -> None:
        pass  # Acme 没有需要补齐或导入的选项

    @classmethod
    def getHarness(cls, config):
        return AcmeHarness(config, AcmeSerializer())
```

实际向仓库接入产品时，先在[类模型](../mmds/agent-class-model.mmd)与[契约](../AGENT.md)中确定产品职责，再实现这些类。在 `agentrig/harness/__init__.py` 中导入工厂，并把 `"AcmeHarnessFactory"` 加入 `__all__`。构建器按 `Factory.name` 精确匹配，找不到或重名都会报错。

工厂导出且 `acme` 命令可用后，应用端只需选择产品和提问：

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer

builder = AgentConfigBuilder().harness.name("acme")
ctx = AgentContext()
with Agent(builder) as agent:
    result = agent.run(ctx, "三个测试都在创建同一张表时失败，先查什么？")
    print(result.status.name, [t.content for t in result.getTurns() if isinstance(t, Answer)])
```

---

## 换成真实产品后，哪些地方会不同？

- **逐步收到结果**：像 Native 一样，先交付能独立核验的文本，等请求和回执配对后再交付工具记录。若后面失败，已经交付的前缀仍然有用。
- **一次导出完整会话**：像 OpenCode 一样，先核对导入的历史和本轮输入，再选取增量。Serializer 不记消费进度，重复合入同一片段会重复写入或触发身份冲突。
- **需要沙箱或命令权限**：由工厂声明依赖路径和独占缓存目录，构建器与运行配置负责创建和回收。沙箱下的命令探测也要在隔离环境内执行。要支持 CLI 工具，工厂还必须能判断当前配置是否真正授权命令执行。详见[工厂契约](reference/05-harness-contracts.md#2-harnessfactory)。

## 怎样验证接入？

不必先接真实模型。让测试用的 `acme` 按下面三种方式输出，全部以 0 退出，观察 `agent.run()` 返回的结果：

| 标准输出 | 预期 `result.status` | `result.getTurns()` 中应有的记录 |
| --- | --- | --- |
| `检查连接归还路径`，下一行 `ACME_DONE` | `SUCCEEDED` | 本轮 `Prompt` 和一个 `Answer`，回答里没有结束标记 |
| `这三条失败都来自……`，随后退出 | `FAILED` | 空列表；原历史没有多出孤立问题 |
| 只有 `ACME_DONE` | `FAILED` | 空列表；完成标记本身不是回答 |

最后对第一种情况再追问一次，检查第二次送入 CLI 的消息里，上一轮的问题和答案各出现一次。若出现两次，先检查 `emit` 是否把已经导入的历史又交了一遍。

---

上一篇：[04. 上下文、持久化与跨产品切换](04-context.md) ｜ 下一篇：[06. 自定义 CLI 工具与结构化反馈](06-clitool.md) ｜ 查阅完整接口：[参考手册](reference/README.md)
