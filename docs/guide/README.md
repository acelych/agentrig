# AgentRig 使用指南

> 本指南按本轮[目标契约](../AGENT.md)编写。Prompt 受理、CLI 工具独占、JSON 值操作和 Harness 扩展签名的实现进度见[迭代交接](../INSIGHTS.md)。

AgentRig 是一个仅依赖 Python 标准库的 Agent 执行库，要求 Python 3.11 及以上版本。它不替你编排业务流程，也不内置业务提示词，只解决四件事：组织配置、管理对话上下文、适配不同的 Agent 产品、把命令执行关在可控的边界里。

## 从一段代码开始

如果本机已经配置好默认模型，用 AgentRig 跑完一次任务只需要下面几行代码：

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Status

builder = AgentConfigBuilder.default()
context = AgentContext()

with Agent(builder) as agent:
    result = agent.run(context, "检查当前目录，指出项目的入口文件")
    if result.status is Status.SUCCEEDED:
        print([t.content for t in result.turns if isinstance(t, Answer)])
```

这段代码里一共出现了四个对象，它们各自只管一件事：

- `AgentConfigBuilder` 是配置草稿。你可以随意修改、复制、保存成文件，它不会建目录，也不会启动任何进程。
- `Agent` 是运行主体。进入 `with` 语句时，它根据草稿生成冻结配置，创建所选的执行后端和命令执行环境；退出 `with` 时统一清理临时资源。
- `AgentContext` 是对话记录，由你自己创建和保管。即使关闭了 `Agent`，对话内容依然留在 `context` 里，随时可以存盘，也可以交给下一个换了模型的 `Agent` 继续执行。
- `AgentResult` 记录本轮状态、新增记录引用、子会话、CLI 工具结果和事件列表。

```mermaid
flowchart LR
    B["AgentConfigBuilder<br/>配置草稿"] -->|"build() 校验并冻结"| C["AgentConfig<br/>运行配置"]
    C -->|"Agent(builder)"| A["Agent<br/>运行主体"]
    X["AgentContext<br/>对话记录"] -.->|"run / arun"| A
    A -.->|"更新上下文并返回"| R["AgentResult<br/>本次结果"]
```

这四个对象的分工，就是整套库的骨架。

---

## 本指南的组织方式

这份文档分成两部分，可以按你的当前需求直接跳转。

### 一、使用教程

按实际工作目标组织。每一篇都会比较“为了达到同一个目的，库里有哪些不同的做法、各自适合什么情况”，适合上手、选型和排查问题。

| 章节 | 解决的问题 | 主要内容 |
| --- | --- | --- |
| [01. 配置与模型发现](01-configuration.md) | 如何准备一份可运行的配置 | 四种配置来源对比、远端模型探测、独立配置文件、切换默认数据目录 |
| [02. 执行、流式输出与取消](02-execution.md) | 如何驱动任务、观察进度并安全中止 | 阻塞与后台调用、独立迭代、取消与记录保留 |
| [03. 工作区、环境变量与沙箱](03-isolation.md) | 如何控制文件读写、环境变量与进程权限 | 临时工作区与既有目录、三层环境变量、Linux `bwrap` 原路径白名单 |
| [04. 上下文、持久化与跨产品切换](04-context.md) | 如何传入背景材料、保存会话并更换产品 | 四层背景输入、不启动 Agent 读写历史、在 Native 与 OpenCode 间切换 |
| [05. 接入新的 Harness 产品](05-extending-harness.md) | 如何把其他 Agent 产品接入同一套接口 | 四个核心扩展类、沙箱路径声明、接入约束与检查清单 |
| [06. 自定义 CLI 工具与结构化反馈](06-clitool.md) | 如何通过 `builder.clits.add()` 配置工具 | `hookInit()` 业务参数、`schema()` 与 `"validator"`、查询与提交回调、Skill 注入与 `sandbox` 透传 |

### 二、参考手册

按对象和模块列出建模类型的签名、字段、方法和校验规则。

> 执行状态和 CLI 工具生命周期示例采用[统一状态契约](../AGENT.md#31a-统一执行状态)。

| 分卷 | 内容范围 |
| --- | --- |
| [手册目录](reference/README.md) | 建模类型的总索引、导入规则与命名约定 |
| [01. 配置构建器](reference/01-builders.md) | `AgentConfigBuilder`、`EnvConfigBuilder`、`ProviderConfigBuilder`、`HarnessConfigBuilder`、`CliToolConfigBuilder` |
| [02. 配置值与模型规格](reference/02-config-values.md) | `AgentConfig`、`EnvConfig`、`HarnessConfig`、`ProviderConfig`、`ProviderSpec`、`ModelSpec`、`ApiFormat` |
| [03. 运行时、执行设施与 CLI 工具](reference/03-runtime.md) | `Agent`、`AgentResult`、`Status`、`Execution`、`ExecutionResult`、`CliTool`、`CliToolResult` |
| [04. 上下文与轮次模型](reference/04-context-turns.md) | `AgentContext`、工具声明、常驻材料、交互及工具记录 |
| [05. Harness 扩展契约与内置产品](reference/05-harness-contracts.md) | `RequiredPath`、`HarnessFactory`、`Harness`、`HarnessState`、`HarnessSerializer`、`HarnessContext`，以及 Native 与 OpenCode 两套产品 |

---

## 其他文档

- 需要逐条核对协议细节与异常约定：[设计契约](../AGENT.md) 与 [类模型](../mmds/agent-class-model.mmd)
- 想了解整套接口背后的建模原则：[设计哲学与设计模式](../PHILOSOPHY.md)
- 从旧包 `kplibr.agent` 迁移：[独立包迁移说明](../MIGRATION.md)
