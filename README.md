# AgentRig

AgentRig 是纯标准库实现的 Python Agent 执行底座包（Python ≥ 3.11），面向非交互式编程调用，将静态配置、对话上下文、多产品执行与进程隔离收口在同一套边界内。

## 快速开始

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext

with Agent(AgentConfigBuilder.loadFrom()) as agent:
    result = agent.run(AgentContext(), "总结当前工作区的核心模块")
    print(result.text)
```

默认静态配置文件位于 `~/.agents/agentrig/config.json`，用于存放 `provider_config`、可选全局默认（`default_harness` / `default_model` / `default_options`）与乐观锁 `revision`。未设置全局默认时，独立 `AgentConfigBuilder()` 默认选用 `native` 与 `host` 模式。

## 核心构成

- **`agentrig`**（公共调用入口）：`Agent`、`AgentConfigBuilder`、`ProviderConfigBuilder`、`AgentConfig`、`AgentContext`（含 `PersistContext`、8 类标准 `ToolCall` 与 `CustomToolCall`）以及 `AgentResult` / `AgentResultStatus`。支持 `with` 上下文管理与 `run` / `stream` / `arun` / `astream`。
- **`agentrig.harness`**（扩展契约与内置产品族）：定义 `HarnessFactory` / `Harness` / `HarnessSerializer` / `HarnessContext`，通过 `__all__` 显式导出具体工厂。当前内置两个产品：
  - `native`：基于独立 `python -I` 子进程的最小 OpenAI-compatible 模型循环与显式授权的 `run_command` 工具。
  - `opencode`：对接本机外部 `opencode` CLI，支持其原生工具集与逐行 NDJSON 增量输出。
- **`agentrig.exec`**（常驻执行与隔离）：`Execution` 与 `ExecutionResult`，负责子进程调度、流式管道、取消回收以及基于 Linux `bwrap` 的原路径白名单沙箱（不做虚拟路径映射）。

依赖方向严格单向：`agentrig -> harness -> exec`。运行 `opencode` 需要本机已安装 `opencode` 可执行文件；启用 `sandbox` 模式需要 Linux 与 `bwrap`。

## 安装与测试

```bash
pip install -e ".[test]"
python -m pytest -q
```

`tests_e2e/agent_live/` 下的真实模型测试不包含在默认套件中，需要显式设置 `AGENTRIG_LIVE=1` 才会运行。

## 文档

- [使用指南](docs/GUIDE.md)：配置构建、沙箱、流式／异步观测、上下文管理与扩展新 Harness。
- [设计契约](docs/AGENT.md)：参与者、依赖规则、配置管理、上下文与两套产品的完整规格。
- [设计哲学与模式](docs/PHILOSOPHY.md)：软件本体论、五种对象范畴、模式取舍与反模式红线。
- [类模型](docs/mmds/agent-class-model.mmd)：Mermaid UML 结构基线。
- [独立包迁移说明](docs/MIGRATION.md)：从 `kplibr.agent` 拆分后的导入映射与边界说明。
