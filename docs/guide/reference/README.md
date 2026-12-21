# 类型与结构参考手册

如果你已经跑通了[使用教程](../README.md)里的示例，接下来想精确核对某个类的构造参数、默认值、异常边界，或者打算扩展新的 Harness，可以从这里直接查阅。

## 按问题查接口

| 现在要做什么 | 先查哪一项 | 容易混淆的地方 |
| --- | --- | --- |
| 只改一个后端选项 | [HarnessConfigBuilder](01-builders.md#4-harnessconfigbuilder) | 顶层键增量更新，同名权限表整体替换 |
| 确认这次究竟用了哪个模型 | [ProviderConfig](02-config-values.md#5-providerconfig) | `builder` 是草稿，`agent.cfg` 是实例生效值；OpenCode 也可能自己选模型 |
| 等到可以启动下一轮 | [AgentResult](03-runtime.md#2-agentresult) | 读完工具提交后仍需等主会话收尾 |
| 将命令退出码与会话状态分开 | [ExecutionResult](03-runtime.md#5-executionresult) · [Status](03-runtime.md#3-status) | 模型可以成功解释一次失败的测试 |
| 把模型的提交交给应用 | [CliTool](03-runtime.md#6-clitool) · [CliToolResult](03-runtime.md#7-clitoolresult) | `answers` 是接受的输入，`hookReply` 返回值是给模型的反馈 |
| 找到某一次子调用的原始记录 | [SubagentToolCall](04-context-turns.md#17-subagenttoolcall) | `call_id` 区分调用，`session_id` 查历史，`requested_session_id` 记录请求 |
| 接入自己的后端 | [HarnessFactory](05-harness-contracts.md#2-harnessfactory) · [交付增量](05-harness-contracts.md#在运行中报告进展) | 只提交新增片段，由基类合入历史并发布事件 |

下面按对象职责列出完整索引。各分卷包括：

1. **契约**：导入入口、构造方法、字段、属性、方法、默认值和校验规则。
2. **为什么这样设计**：它解决了什么具体的工程问题，如果不拆出这个边界会踩什么坑。
3. **用法**：最小但真实的调用与协作示例。
4. **使用约定与职责归属**：接入条件、协作对象及生命周期边界。

---

## 五个部分与建模类型

执行路径是 `agentrig` → `agentrig.harness` → `agentrig.exec`。各层使用的配置值、结果与上下文在 `agentrig.utils` 中定义。`agentrig.clits` 提供 CLI 工具契约和命令行客户端。

| 部分 | 文档 | 包含的类型 | 数量 |
| --- | --- | --- | ---: |
| 一、配置构建器 | [01-builders.md](./01-builders.md) | `AgentConfigBuilder`、`EnvConfigBuilder`、`ProviderConfigBuilder`、`HarnessConfigBuilder`、`CliToolConfigBuilder` | 5 |
| 二、配置值与模型规格 | [02-config-values.md](./02-config-values.md) | `AgentConfig`、`EnvConfig`、`HarnessConfig`、`CliToolConfig`、`ProviderConfig`、`ProviderSpec`、`ModelSpec`、`ApiFormat` | 8 |
| 三、运行时、执行设施与 CLI 工具 | [03-runtime.md](./03-runtime.md) | `Agent`、`AgentResult`、`AgentEvent`、`Status`、`Execution`、`ExecutionResult`、`CliTool`、`CliToolResult` | 8 |
| 四、上下文与轮次模型 | [04-context-turns.md](./04-context-turns.md) | `AgentContext`、`PersistContext`、`ToolDesc`、`CustomToolDesc`、`TurnContext`、`Prompt`、`File`、`FileType`、`Reasoning`、`ReasoningState`、`Answer`、`Compaction`、`ToolCall`、`ReadToolCall`、`WriteToolCall`、`EditToolCall`、`GrepToolCall`、`GlobToolCall`、`WebFetchToolCall`、`SubagentToolCall`、`BashToolCall`、`SkillToolCall`、`CustomToolCall` | 23 |
| 五、Harness 扩展契约与内置产品 | [05-harness-contracts.md](./05-harness-contracts.md) | `HarnessFactory`、`Harness`、`HarnessState`、`HarnessSerializer`、`HarnessContext`、`NativeHarnessFactory`、`NativeHarness`、`NativeSerializer`、`NativeContext`、`OpenCodeHarnessFactory`、`OpenCodeHarness`、`OpenCodeSerializer`、`OpenCodeContext`、`CodexHarnessFactory`、`CodexHarness`、`CodexSerializer`、`CodexContext` | 17 |

索引对应[类模型](../../mmds/agent-class-model.mmd)，类型及成员由 `tests/test_class_model_parity.py` 双向核对。

---

## 分层导入规则

- **应用代码**：统一从根包 `from agentrig import ...` 导入，包含 `Agent`、`AgentConfig`、三类公开构建器、`CliTool`、`CliToolResult`、规格与结果对象以及全部上下文和轮次类型。
- **产品扩展代码**：从 `agentrig.harness` 导入 `HarnessFactory`、`Harness`、`HarnessSerializer`、`HarnessContext`、`HarnessState`，以及内置工厂 `NativeHarnessFactory`、`OpenCodeHarnessFactory`。
- **底层配置与执行对象**：`EnvConfig`、`HarnessConfig`、`CliToolConfig`、`ProviderConfig` 位于 `agentrig.utils`，`Execution`、`ExecutionResult` 位于 `agentrig.exec`。它们随 `Agent` 或 `Harness` 提供，应用层通常不必直接构造。

---

## 命名规则

- **类名**：`PascalCase`，例如 `AgentConfigBuilder`、`BashToolCall`。
- **字段名**：`snake_case`，例如 `owns_workspace`、`session_id`、`api_format`。
- **方法名**：`lowerCamelCase`，例如 `getEnv()`、`selectEffort()`、`getTurns()`、`getProvidedModelList()`。
- **唯一例外**：构建器上与静态字段同名的读写方法沿用字段名，如 `env.env_vals()`。
