# AgentRig 开发约束

AgentRig 是独立的上游通用执行包，严禁反向依赖任何下游应用的配置、领域类型、提示词、CLI、工作流、存储或源码树路径。

## 架构边界

- **单向依赖**：严格保持 `agentrig -> harness -> exec` 的分层方向与现有对象边界。
- **分层入口**：应用层只从根入口 `from agentrig import ...` 导入；扩展契约与产品工厂位于 `agentrig.harness`；系统执行设施位于 `agentrig.exec`。
- **生命周期归属**：保持 `Agent`、`Harness` 与 `Execution`（`agent.exe`）同构生命周期；`AgentContext` 始终由调用方创建并持有，不随 `Agent.close()` 消亡。
- **显式产品发现**：新增产品工厂直接导出到 `agentrig.harness.__all__`，不要引入全局注册表或插件加载器。
- **位置无关**：包内资源（如 `agentrig/prompts/*.md`）与子进程启动路径（如 `native/transport.py`）不得依赖仓库检出位置。
- **测试分层**：测试必须归类为 `unit`、`integration` 或 `e2e`；真实模型测试（`tests_e2e/agent_live/`）保持 opt-in，不得进入默认测试套件。

## 模型先行与验证

- 改动公开契约、对象所有权或跨模块依赖前，先阅读 [docs/AGENT.md](docs/AGENT.md) 与 [docs/PHILOSOPHY.md](docs/PHILOSOPHY.md)，并同步更新 [docs/mmds/agent-class-model.mmd](docs/mmds/agent-class-model.mmd)。
- 运行默认测试套件：`python -m pytest -q`。
