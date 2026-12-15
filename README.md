# AgentRig

AgentRig 是纯标准库实现的 Python Agent 执行底座包（Python ≥ 3.11），面向非交互式编程调用，将静态配置、对话上下文、多产品执行与进程隔离收口在同一套边界内。

## 快速开始

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer

builder = AgentConfigBuilder.default().env.workspace(Path.cwd())
with Agent(builder) as agent:
    result = agent.run(AgentContext(), ("根据项目说明总结核心模块", ["README.md"]))
    for turn in result.getTurns():
        if isinstance(turn, Answer):
            print(turn.content)
```

在含有 `README.md` 的项目根目录运行上例。未设置工作区时，Agent 会新建临时目录。首次使用请先[配置模型](docs/guide/01-configuration.md)。

`EnvConfigBuilder.HOME`、`HOME_CONTEXTS`、`HOME_CACHE` 定义进程级目录基线（均以 `Path` 存储，初值分别为 `~/.agents/agentrig` 及其 `contexts`、`cache` 子目录），可通过类方法 `EnvConfigBuilder.home(path)` 一键切换并自动联动更新三个常量。`HOME/config.json` 存放全局 provider 与可选默认项，供无参数 `AgentConfigBuilder.default()` / `getProviderList()` 读取；上下文持久化省略目录时使用 `HOME_CONTEXTS`。Builder 蓝图通过 `save(path)` / `load(path)` 存取，但不序列化这三个类常量。

CLI 工具通过 `builder.clits.add(ToolType, *args, **kwargs)` 在内存中登记。`Agent(builder)` 为每个工具创建独立实例，业务参数由 `hookInit()` 接收。内存派生保留声明，配置文件读写忽略 `clits`。详见[CLI 工具教程](docs/guide/06-clitool.md)。

## 核心构成

> 进程、会话、工具调用与 CLI 服务使用统一的 [`Status`](docs/AGENT.md#31a-统一执行状态)，分别按自己的完成条件裁定结果。`CliTool` 按轮创建可变记录，支持幂等停止、非阻塞取消和清理重试。

- **`agentrig`**（公共调用入口）：`agent.run(ctx, prompt)` 等到收尾，`agent.arun(ctx, prompt)` 先返回本轮结果，无需 `await`。可以边跑边看记录、工具提交和事件，也可以随时用 `result.join()` 等本轮结束。[执行示例](docs/guide/02-execution.md)
- **`agentrig.harness`**（扩展契约与内置产品族）：定义 `HarnessFactory` / `Harness` / `HarnessSerializer` / `HarnessContext`，通过 `__all__` 显式导出具体工厂。当前内置两个产品：
  - `native`：基于独立 `python -I` 子进程的最小 OpenAI-compatible 模型循环与显式授权的 `run_command` 工具。
  - `opencode`：逐行接收原生 CLI 事件，取得权威 export 后交付可核验的记录。
- **`agentrig.exec`**（常驻执行与隔离）：`Execution` 与 `ExecutionResult`，负责子进程调度、流式管道、取消回收以及基于 Linux `bwrap` 的原路径白名单沙箱（不做虚拟路径映射）。

依赖方向严格单向：`agentrig -> harness -> exec`。运行 `opencode` 需要本机已安装 `opencode` 可执行文件；启用 `sandbox` 模式需要 Linux 与 `bwrap`。

## 安装与测试

### 方式一：克隆仓库并通过管理脚本安装到当前 Python 环境

```bash
git clone <repo-url> agentrig
cd agentrig

./scripts/setup.py                      # 交互式菜单（方向键选择，含 git describe 版本对比）
./scripts/setup.py install              # 安装到当前激活的 Python 3.11+ 环境
./scripts/setup.py install -e           # 可编辑模式（开发联调推荐）
./scripts/setup.py install --with-test  # 一并安装 pytest 测试依赖
./scripts/setup.py update               # git pull --ff-only 并在版本变化时刷新安装
./scripts/setup.py reinstall            # 强制重装
./scripts/setup.py uninstall            # 卸载（不删除 ~/.agents/agentrig/）
./scripts/setup.py status               # 查看当前环境并对比已安装与目标版本（git describe）
```

`./scripts/setup.sh` 作为薄入口保留，与 `./scripts/setup.py` 参数完全等价。脚本优先使用目标环境的 `pip`，若虚拟环境由 `uv` 创建且未内置 `pip` 则自动回退到 `uv pip`，无 `setuptools` 时自动离线打包安装；也可通过 `--python <path>` 或环境变量 `PYTHON` 指定解释器。

### 交互式配置 `~/.agents/agentrig/config.json`

```bash
./scripts/config.py                     # 交互式 CRUD（Providers / Models / Defaults / Validate）
./scripts/config.py --show              # 查看脱敏后的配置摘要与 JSON
./scripts/config.py --validate          # 校验当前默认配置
./scripts/config.py --root ./my-cfg     # 指定独立配置目录
```

`./scripts/config.sh` 作为薄入口保留，与 `./scripts/config.py` 参数完全等价。`scripts/setup.py` 与 `scripts/config.py` 共用纯标准库终端交互层 [scripts/_tui.py](scripts/_tui.py)；`scripts/config.py` 负责 `~/.agents/agentrig/config.json` 的交互式 CRUD（`0700`/`0600` 原子写与凭据脱敏），并复用 `ProviderSpec`/`ModelSpec`/`ProviderConfigBuilder` 校验契约。

### 方式二：下游项目通过 Git URL 直接声明依赖

不上传 PyPI 时，下游项目可直接在 `pyproject.toml` 中按 tag 或 commit 声明依赖：

```toml
dependencies = [
    "agentrig @ git+https://<host>/<org>/agentrig.git@<tag-or-commit>",
]
```

### 运行测试

```bash
python -m pytest -q
```

`tests_e2e/agent_live/` 下的真实模型测试不包含在默认套件中，需要显式设置 `AGENTRIG_LIVE=1` 才会运行。

## 文档

- [使用指南](docs/guide/README.md)：按真实工程目标组织的实务教程（配置、执行与流式观测、沙箱隔离、上下文复用、扩展 Harness 与自定义 CLI 工具）。
- [类型与结构参考手册](docs/guide/reference/README.md)：配置、执行、上下文与产品扩展契约。
- [设计契约](docs/AGENT.md)：参与者、依赖规则、配置管理、上下文与两套产品的完整规格。
- [设计哲学与模式](docs/PHILOSOPHY.md)：软件本体论、五种对象范畴、模式取舍与反模式红线。
- [类模型](docs/mmds/agent-class-model.mmd)：Mermaid UML 结构基线。
- [独立包迁移说明](docs/MIGRATION.md)：从 `kplibr.agent` 拆分后的导入映射与边界说明。
