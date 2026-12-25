# AgentRig 使用指南

AgentRig 是一个只依赖 Python 标准库的 Agent 执行库，要求 Python 3.11 及以上版本。你决定要做什么、怎样验收；AgentRig 负责执行任务、交付记录和管理运行环境。

## 按你正在做的事选一条路

| 目标 | 建议顺序 | 做完后试着验证 |
| --- | --- | --- |
| **给 CI 接一名审查员** | [选后端和权限](01-configuration.md) → [收取结构化发现](06-clitool.md) → [隔离工作区](03-isolation.md) | 故意报错一行。错误有没有返回给 Agent？错误记录有没有混入业务队列？ |
| **做一个能停、能回看的进度面板** | [观察一轮执行](02-execution.md) → [保存与恢复](04-context.md) | 任务结束后再打开第二个面板，能否读到第一条记录？下一轮会污染旧面板吗？ |
| **把团队的 CLI 接成新后端** | [判定一次执行的结果](02-execution.md) → [接入 Harness](05-extending-harness.md) → [适配清单与踩坑档案](reference/06-harness-adaptation.md) | CLI 只输出半句却以 0 退出时，应用能否发现失败？ |

第一次使用，先读下面的短例子。已经在做工程集成，可以直接跳到对应章节。每章末尾都有进一步验证的方法和对应手册。

## 从一段代码开始

刚接手一个仓库，想知道怎样跑起第一个示例？先让 Agent 读项目说明。下面假设你已[配置默认模型](01-configuration.md)，并且当前目录有 `README.md`。

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Status

builder = AgentConfigBuilder.default().env.workspace(Path.cwd())
context = AgentContext()

with Agent(builder) as agent:
    result = agent.run(context, [Path("README.md"), "根据项目说明，列出运行第一个示例的步骤。"])

if result.status is Status.SUCCEEDED:
    for turn in result.getTurns():
        if isinstance(turn, Answer):
            print(turn.content)
else:
    print("会话未完成：", result.status.name)
```

`Path.cwd()` 把项目根目录设为工作区，`Path("README.md")` 指定要交给模型的文件。只设置工作区不会自动把文件发给模型；省略工作区则会得到一个新的临时目录。

留意 `print` 的缩进：退出 `with` 后，仍然可以读结果。这里有四个常用对象：

- `AgentConfigBuilder` 是配置草稿。可以在创建 Agent 前选择产品、模型和工作区。读取产品默认配置时可能探测本机 CLI。
- `Agent(builder)` 在构造时创建运行配置、执行后端和命令环境；退出 `with` 时关闭服务并清理自有资源。
- `AgentContext` 是对话记录，由你自己创建和保管。即使关闭了 `Agent`，对话内容依然留在 `context` 里，随时可以存盘，也可以交给下一个换了模型的 `Agent` 继续执行。
- `AgentResult` 记录本轮状态、事件、子会话和 CLI 工具结果。用 `getTurns()` 取已交付的记录，`getEventIter()` 看进度，`join()` 等本轮结束。

```mermaid
flowchart LR
    B["AgentConfigBuilder<br/>配置草稿"] -->|"Agent(builder)"| A["Agent<br/>运行主体"]
    A -->|"读取历史、追加记录"| X["AgentContext<br/>连续会话"]
    A -->|"run / arun 返回"| R["AgentResult<br/>本轮结果"]
```

想接着问第二个问题，复用 `context`。想在任务完成前打开进度面板，见[第 02 章](02-execution.md)。

## 不接模型，先看程序怎样验收

在装好测试依赖的仓库根目录运行：

```bash
python -m pytest -q tests/clits/test_clitool_e2e.py
```

这个[预订示例](../../tests/clits/test_clitool_e2e.py)用本地 HTTP 服务扮演模型，实际启动 Native、命令客户端和 Python 工具。第一次提交的时段已被占用，工具拒收；替身根据反馈改选另一时段，取得回执，下一轮再用这个回执确认预订。你可以从 `ReserveSlot.hookReply()` 看拒收条件，从 `BookingModel.respond()` 看下一步如何依赖上一条真实回执。

这个实验验证的是**程序能否把一次拒收送回去、把一次成功带到下一轮**。替身的选择是预先写好的。换成真实模型后，应用仍要检查是否真的收到了合格提交。

---

## 本指南的组织方式

这份文档分成两部分，可以按你的当前需求直接跳转。

### 一、使用教程

前四章面向应用调用方。要向现有产品提供自己的工具，直接读第 06 章；只有接入新的执行后端才需要第 05 章。

| 章节 | 解决的问题 | 主要内容 |
| --- | --- | --- |
| [01. 配置与模型发现](01-configuration.md) | 如何准备一份可运行的配置 | 四种配置来源对比、远端模型探测、独立配置文件、切换默认数据目录 |
| [02. 执行、流式输出与取消](02-execution.md) | 如何驱动任务、观察进度并安全中止 | 阻塞与后台调用、独立迭代、取消与记录保留 |
| [03. 工作区、环境变量与沙箱](03-isolation.md) | 如何控制文件读写、环境变量与进程权限 | 临时工作区与既有目录、三层环境变量、Linux `bwrap` 原路径白名单 |
| [04. 上下文、持久化与跨产品切换](04-context.md) | 如何传入背景材料、保存会话并更换产品 | 四层背景输入、不启动 Agent 读写历史、在 Native 与 OpenCode 间切换 |
| [05. 接入新的 Harness 产品](05-extending-harness.md) | 如何把其他 Agent 产品接入同一套接口 | 用 `acme` 演示消息转换、`emit`、完成判断和工厂注册 |
| [06. 自定义 CLI 工具与结构化反馈](06-clitool.md) | 如何通过 `builder.clits.add()` 配置工具 | `hookInit()` 业务参数、`schema()` 与 `"validator"`、查询与提交回调、Skill 注入与 `sandbox` 透传 |

### 二、参考手册

按对象和模块列出建模类型的签名、字段、方法和校验规则。

> 执行状态和 CLI 工具生命周期示例采用[统一状态契约](../AGENT.md#31a-统一执行状态)。

| 分卷 | 内容范围 |
| --- | --- |
| [手册目录](reference/README.md) | 建模类型的总索引、导入规则与命名约定 |
| [01. 配置构建器](reference/01-builders.md) | `AgentConfigBuilder`、`EnvConfigBuilder`、`ProviderConfigBuilder`、`HarnessConfigBuilder`、`CliToolConfigBuilder` |
| [02. 配置值与模型规格](reference/02-config-values.md) | `AgentConfig`、`EnvConfig`、`HarnessConfig`、`CliToolConfig`、`ProviderConfig`、`ProviderSpec`、`ModelSpec`、`ApiFormat` |
| [03. 运行时、执行设施与 CLI 工具](reference/03-runtime.md) | `Agent`、`AgentResult`、`AgentEvent`、`Status`、`Execution`、`ExecutionResult`、`CliTool`、`CliToolResult` |
| [04. 上下文与轮次模型](reference/04-context-turns.md) | `AgentContext`、工具声明、常驻材料、交互及工具记录 |
| [05. Harness 扩展契约与内置产品](reference/05-harness-contracts.md) | `HarnessFactory`、`Harness`、`HarnessState`、`HarnessSerializer`、`HarnessContext`，以及 Native 与 OpenCode 两套产品 |

---

## 其他文档

- 需要逐条核对协议细节与异常约定：[设计契约](../AGENT.md) 与 [类模型](../mmds/agent-class-model.mmd)
- 想了解整套接口背后的建模原则：[设计哲学与设计模式](../PHILOSOPHY.md)
- 从旧包 `kplibr.agent` 迁移：[独立包迁移说明](../MIGRATION.md)
