# 四、上下文与轮次模型

## AgentContext 与 PersistContext

`AgentContext(*, persist=None, turns=None)` 自动分配 `id`、`revision=0`、独立锁和缺省常驻区。`validate()` 检查记录身份及压缩引用；`save(directory=None)`、`load(id, directory=None)`、`listContexts(directory=None)` 管理磁盘记录，`toJson/fromJson` 往返结构。`fork` 及复制操作不共享锁或可变内容。使用示例见[上下文指南](../04-context.md)。

| 常驻字段 | 语义 |
| --- | --- |
| `system` | 可选基础提示词，缺省 `None`，明确提供时替换 |
| `instructions` | 有序的字符串正文或 Path 文件，按顺序投放 |
| `tools` | 有序的 `ToolDesc` 或其产品扩展 |
| `skills` | 技能名到 `(cue, str 或 Path)` 的映射，字符串是内联正文，路径可表示目录 |

持久化区分正文与路径。技能声明不表示已加载，工具说明不授予能力。产品可在运行时补充默认内容。空输入与完整服务端请求不要求相等。

## 工具声明

`ToolDesc` 表达 `name`、`description`、输入 Schema `parameters`、`strict`、`defer_loading`，保留缺省与显式 false 的区别。`CustomToolDesc` 另有非空 `harness` 和可含嵌套 JSON 的 `custom`，用于产品特有文法或命名空间等声明。不能以同名额外字段覆盖基础值。声明、真实授权与执行实现分离；无法兑现的显式声明应报不支持。

## TurnContext

每条记录有非空且在列表内唯一的 `id`。`Prompt(content, files, skills)` 可引用文件和技能；`Answer.content` 表达回答；`Reasoning` 以 `ReasoningState.FULL`、`SUMMARY` 或 `UNAVAILABLE` 区分推理正文、摘要和不可用。`Compaction(content, replaces_through, continuation=None)` 是会话摘要，引用被替代前缀的最后一个 turn。原历史保留，投影时先替换前缀，再保留尾部并追加可选续跑提示，不重复解析已被替代的文件。

## ToolCall

完整请求与响应配对才成为记录。共有 `call_id`、终态 `status` 和可选 `error`。持久化按状态名称小写编码。字段详见[结构图](../../mmds/agent-class-model.mmd)。

| 类型 | 记录内容 |
| --- | --- |
| `ReadToolCall` | 路径、偏移、限制、正文和截断 |
| `WriteToolCall` | 路径、写入内容、原存在性和输出 |
| `EditToolCall` | 路径、行号与前后内容 |
| `GrepToolCall` | 模式、目录、过滤条件、匹配及截断 |
| `GlobToolCall` | 模式、目录、匹配路径及截断 |
| `BashToolCall` | 命令、工作目录、输入、退出码、标准输出及错误流 |
| `WebFetchToolCall` | URL、请求格式、响应正文与内容类型 |
| `SkillToolCall` | 技能名、实际输出、可选基目录；后续脚本及读取独立记录 |
| `SubagentToolCall` | `agent_type`、`description`、启动 `prompt`、实际 `output`、可选 `session_id`。父记录不嵌套子上下文 |
| `CustomToolCall` | `harness_name`、名称、请求和响应，保留无法无损标准化的产品交互 |
