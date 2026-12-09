# 类型与结构参考手册

如果你已经跑通了[使用教程](../README.md)里的示例，接下来想精确核对某个类的构造参数、默认值、异常边界，或者打算扩展新的 Harness，可以从这里直接查阅。

本手册按依赖分层与对象职责，将 `agentrig` 的全部 52 个建模类分成五个部分，逐一写全。每个类固定包含四个小节：

1. **契约**：导入入口、构造方法、字段、属性、方法、默认值和校验规则。
2. **为什么这样设计**：它解决了什么具体的工程问题，如果不拆出这个边界会踩什么坑。
3. **用法**：最小但真实的调用与协作示例。
4. **明确不做什么**：它刻意拒绝承担的职责与常见误用。

---

## 五个部分与全部 52 个建模类

模块依赖严格保持单向：`agentrig`（公开入口与构建层）→ `agentrig.utils`（配置值、结果与上下文）→ `agentrig.harness`（扩展契约与内置产品）→ `agentrig.exec`（进程执行与沙箱）；`agentrig.clits` 定义运行期 CLI 工具契约、固定转发客户端与 `agentrig-cli-tools` Skill 目录，由 `Agent` 在构造与运行期编排。

| 部分 | 文档 | 包含的类型 | 数量 |
| --- | --- | --- | ---: |
| 一、配置构建器 | [01-builders.md](./01-builders.md) | `AgentConfigBuilder`、`EnvConfigBuilder`、`ProviderConfigBuilder`、`HarnessConfigBuilder` | 4 |
| 二、配置值与模型规格 | [02-config-values.md](./02-config-values.md) | `AgentConfig`、`EnvConfig`、`HarnessConfig`、`ProviderConfig`、`ProviderSpec`、`ModelSpec`、`ApiFormat` | 7 |
| 三、运行时、执行设施与 CLI 工具 | [03-runtime.md](./03-runtime.md) | `Agent`、`AgentResult`、`AgentResultStatus`、`Execution`、`ExecutionResult`、`CliTool`、`CliToolResult` | 7 |
| 四、上下文与轮次模型 | [04-context-turns.md](./04-context-turns.md) | `AgentContext`、`PersistContext`、`SystemContext`、`ProjectContext`、`TurnContext`、`Prompt`、`Reasoning`、`ReasoningState`、`Answer`、`ToolCall`、`ToolStatus`、`ReadToolCall`、`WriteToolCall`、`EditToolCall`、`GrepToolCall`、`GlobToolCall`、`WebFetchToolCall`、`SubagentToolCall`、`BashToolCall`、`CustomToolCall` | 20 |
| 五、Harness 扩展契约与内置产品 | [05-harness-contracts.md](./05-harness-contracts.md) | `RequiredPath`、`HarnessFactory`、`Harness`、`HarnessState`、`HarnessSerializer`、`HarnessContext`、`NativeHarnessFactory`、`NativeHarness`、`NativeSerializer`、`NativeContext`、`OpenCodeHarnessFactory`、`OpenCodeHarness`、`OpenCodeSerializer`、`OpenCodeContext` | 14 |

以上 52 个类与 [docs/mmds/agent-class-model.mmd](../../mmds/agent-class-model.mmd) 保持一一对应，由 `tests/test_class_model_parity.py` 强制核对。

---

## 分层导入规则

- **应用代码**：统一从根包 `from agentrig import ...` 导入，包含 `Agent`、`AgentConfig`、三类公开构建器、`CliTool`、`CliToolResult`、规格与结果对象以及全部上下文和轮次类型。
- **产品扩展代码**：从 `agentrig.harness` 导入 `HarnessFactory`、`Harness`、`HarnessSerializer`、`HarnessContext`、`HarnessState`、`RequiredPath`，以及内置工厂 `NativeHarnessFactory`、`OpenCodeHarnessFactory`。
- **底层配置与执行对象**：`EnvConfig`、`HarnessConfig`、`ProviderConfig` 位于 `agentrig.utils`，`Execution`、`ExecutionResult` 位于 `agentrig.exec`。它们随 `Agent` 或 `Harness` 提供，应用层通常不必直接构造。

---

## 命名规则

- **类名**：`PascalCase`，例如 `AgentConfigBuilder`、`BashToolCall`。
- **字段名**：`snake_case`，例如 `owns_workspace`、`added_turn_ids`、`api_format`。
- **方法名**：`lowerCamelCase`，例如 `getEnv()`、`selectEffort()`、`markRunning()`、`getProvidedModelList()`。
- **唯一例外**：构建器上与静态字段同名的读写方法沿用字段名，如 `env.env_vals()`。
