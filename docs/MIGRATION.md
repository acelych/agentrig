# 独立包迁移说明

AgentRig 从 OpenLibr 的 `kplibr/agent/` 拆出，独立为顶层包 `agentrig`。原 OpenLibr 仓库保持不动，其业务侧接入本包属于另行安排的迁移工作。

## 导入与资源路径映射

| 原路径（OpenLibr） | 独立包（AgentRig） |
| --- | --- |
| `from kplibr.agent import ...` | `from agentrig import ...` |
| `from kplibr.agent.harness import ...` | `from agentrig.harness import ...` |
| `from kplibr.agent.exec import ...` | `from agentrig.exec import ...` |
| `kplibr/agent/prompts/*.md` | `agentrig/prompts/*.md` |

## 拆出后的关键边界

- **包内隔离**：工厂发现已改为相对导入，独立使用 `AgentConfigBuilder` 不会意外加载 `kplibr.agent`；内置工具提示词锚定在 `agentrig` 包内；`agentrig/harness/native/transport.py` 保持为真实包文件，供 `python -I` 直接启动。
- **用户数据目录不变**：默认配置与上下文目录继续使用 `~/.agents/agentrig/`，拆出过程不迁移、不复制既有配置、上下文、凭据或临时工作区。
- **不可混用类型宇宙**：`kplibr.agent` 与 `agentrig` 中的同名类属于不同的 Python 包，下游应用必须只选定其一，严禁跨包混用于 `isinstance` 检查或工厂校验。

## 测试范围说明

默认测试套件保留了全部上游 Agent、Harness、Native、OpenCode 与 Execution 用例，未迁入 OpenLibr 专属的 CLI 与 workflow 结构断言。真实模型端到端测试保留在 `tests_e2e/agent_live/`，默认不执行，需显式设置 `AGENTRIG_LIVE=1` 触发。
