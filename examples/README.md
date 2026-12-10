# AgentRig 示例

每个示例围绕一个具体任务，展示应用如何通过公开入口组织配置、上下文与工具。请先安装项目，并准备好 `AgentConfigBuilder.default()` 使用的默认产品、供应商和模型配置，配置方式见[配置教程](../docs/guide/01-configuration.md)。

## 通过 CLI 工具完成三道乘法题

[clitool_multiplication.py](clitool_multiplication.py) 展示一轮完整交互：Agent 查询当前题目，自行计算并提交 JSON；工具验算通过后推进到下一题，三题完成后 Agent 结束会话。

从仓库根目录运行：

```bash
python -m examples.clitool_multiplication
```

`AgentConfigBuilder.default()` 会自动导入所选产品的默认配置，再应用 AgentRig 保存的选项、供应商和模型。OpenCode 默认导入会放行 `ask`，运行时自动处理审批请求并禁用 `question`；无需在示例里再次调用产品 `default()`。如果你在 AgentRig 中保存了限制命令执行的选项，需要调整对应配置，供模型调用 CLI 工具：

| 产品 | `harness.options` 中的授权配置 |
| --- | --- |
| Native | `{"allowedTools": ["run_command"]}` |
| OpenCode | `{"permissions": {"bash": "allow"}}` |

产品、模型与运行模式沿用默认配置；示例选择自动临时工作区，并通过 `with Agent(...)` 管理资源生命周期。使用 `sandbox` 时，需要满足所选产品的安装及路径声明要求，见[环境与沙箱教程](../docs/guide/03-isolation.md)。

代码可以按以下顺序阅读：

1. `MultiplicationTool` 保存三道题和当前题号。
2. `schema()` 声明提交格式，`hookQuery()` 返回格式说明和当前题目。
3. `hookReply()` 验算提交，错误时给出反馈，正确时推进题号。
4. 入口创建 Agent 并运行任务，随后用 `MultiplicationTool.fetch(result)` 取得答案。

`result.status` 表达模型会话是否正常完成；答案数量表达三题任务是否完成。宿主侧的乘法用于验收提交，正确答案由模型自行计算。程序输出按题号排列的 JSON 答案列表。
