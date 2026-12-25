# 03. 工作区、环境变量与沙箱

> 完整签名与资源规则见手册：[02. 配置值与模型规格](reference/02-config-values.md) 与 [03. 运行时与执行设施](reference/03-runtime.md)。

让模型执行本地命令，绕不开四个现实问题：它能在哪个目录里写文件、还能看到哪些外部文件、能读到哪些环境变量，以及任务结束后临时文件谁来清理。

AgentRig 在隔离上坚持两条简单的原则：

1. **原路径白名单**：沙箱内看到的路径和宿主机保持一致，不做虚拟路径映射。模型报出 `/srv/repo/app.py:42` 报错时，你在宿主机上打开的就是同一个路径。
2. **失败即停止**：选择 `"sandbox"` 模式时，如果宿主机缺少 `bwrap` 或者路径权限冲突，直接报错，绝不悄悄退回到 `"host"` 模式。

---

## 路径管理：工作区、资源归属与沙箱授权

### 选择工作区：自动临时目录与显式目录

工作区默认可读写，有两种用法：

| 模式 | 配置方式 | 谁负责清理 | 适用场景 |
| --- | --- | --- | --- |
| 自动临时工作区 | 不调 `env.workspace()`，或传入 `None` | `Agent` 在构建配置时自动创建，退出 `with` 或调用 `close()` 时删除 | 一次性分析或生成草稿，不想弄脏现有仓库 |
| 显式工作区 | `builder.env.workspace("./repo")` | 调用方自己负责，`agent.close()` 绝不会删你的目录 | 直接在现有项目目录上读代码、改代码 |

### 导出临时工作区的成果

假设你要让 Agent 读一份现有仓库，在别处写出 `plan.md`。下面假定当前目录里已有 `source-repo`，默认配置使用 Native 兼容网关，模型支持调用工具。把仓库的绝对路径交给沙箱和 Agent。临时工作区里不会凭空出现一个 `./source-repo`。

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, Status

import sys

source = Path("./source-repo").resolve(strict=True)
builder = (
    AgentConfigBuilder.default()
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"]})
    .env.mode("sandbox")
    .env.paths([(source, False)])
)

with Agent(builder) as agent:
    result = agent.run(AgentContext(), f"用 {sys.executable} 阅读 {source}，在当前工作区生成重构方案 plan.md")
    if result.status is not Status.SUCCEEDED:
        raise RuntimeError(result.status.name)
    plan = agent.cfg.env.workspace / "plan.md"
    if plan.is_symlink() or not plan.is_file() or not plan.stat().st_size:
        raise ValueError("会话完成，但没有交付非空的 plan.md 文件")
    exported = agent.cfg.env.copyWorkspace(Path("./out/refactor-plan"))
```

这里做了两次检查：`result.status` 告诉你会话是否正常完成，第二次检查确认交付的是非空的普通文件。`copyWorkspace` 会复制整个临时工作区，因此要在退出 `with` 前调用。目标与工作区重合或互相包含时会报错；显式工作区则会告警并返回 `None`。

给两个 Agent 分别传入同一份 `builder`，它们各有一个可写工作区，并且都能读原仓库。导出时请给它们不同的目标目录。把仓库直接设成 `workspace` 则意味着允许写入，即使提示词写了“请只读”。

### 区分访问权限、目录所有权与自动回收

给 Agent 一把钥匙，并不等于把房子送给它。目录也是一样：**允许读写，说明它能在里面工作；负责回收，才意味着关闭时要把目录删掉。** 这两件事分别记录在 `agent.cfg.env` 中：

| 字段 | 回答的问题 | 关闭时的含义 |
| --- | --- | --- |
| `paths` | 沙箱可以访问哪些额外路径？各自只读还是可写？ | 路径授权本身不赋予目录回收责任 |
| `owns_workspace` | 当前工作区是不是为这个 Agent 自动创建的？ | `True` 时回收工作区，`False` 时保留调用方的目录 |
| `owned_paths` | 除工作区外，还为这个 Agent 创建了哪些独占资源目录？ | 回收其中登记的目录，例如产品专属缓存目录 |

拿现有仓库作为工作区，相当于请 Agent 到你的书房里干活：

```python
builder = AgentConfigBuilder.default().env.workspace("./repo")

with Agent(builder) as agent:
    print(agent.cfg.env.workspace)       # Path("./repo")
    print(agent.cfg.env.owns_workspace)  # False

# ./repo 仍然保留，Agent 在其中写入的文件也保留。
```

让 Agent 自动准备工作区，则像给它安排一张临时工作台：用完会连同上面的文件一起收走，所以需要的成果记得先导出。

```python
builder = AgentConfigBuilder.default().env.workspace(None)

with Agent(builder) as agent:
    print(agent.cfg.env.workspace)       # 本次自动分配的临时目录
    print(agent.cfg.env.owns_workspace)  # True
    print(agent.cfg.env.owned_paths)     # 本次额外的独占资源目录，也可能为空

# 自动工作区与 owned_paths 中的目录均由关闭流程回收。
```

产品工厂通过 `getOwnedPaths()` 声明专属缓存目录，构建器创建并登记到 `owned_paths`。普通调用方配置 `workspace` 和 `paths` 即可。CLI 工具的 Socket 目录由 `CliToolConfigBuilder.build()` 独占创建并交由 `CliToolConfig` 持有，在停止工具服务后由 `CliToolConfig.close()`（经 `AgentConfig.close()` 委托）以 `rmdir` 回收空目录，不进入 `EnvConfig.owned_paths`。

因此，给已有资料目录配置 `builder.env.paths([("/srv/data", True)])`，表达的是沙箱可以读写它，**不会因为这个 `True` 就把整个目录交给关闭流程删除**。当然，可写权限仍允许运行中的命令修改或删除目录里的文件；这里区分的是 Agent 关闭时的自动清理责任。

### 配置沙箱路径白名单

在 Linux 上将 `builder.env.mode("sandbox")` 打开后，所有命令都会经过 `bwrap` 启动，开启独立的 user、pid、ipc、uts 命名空间并清除全部 capabilities。

你不需要自己去查动态链接库或 CA 证书在哪里，路径授权分成两部分自动汇聚：

1. **你声明的业务路径**：通过 `builder.env.paths([(path, writable), ...])` 指定。`False` 表示只读挂载，`True` 表示可写挂载。工作区本身自动可写，不需要重复列出。
2. **产品需要的系统路径**：在 `sandbox` 模式下调用 `build()` 时，会自动向所选 `HarnessFactory` 查询运行所需的只读依赖（如解释器、共享库、DNS 与证书）以及产品专属缓存目录，合并进生效的 `cfg.env.paths`。如果你的声明和产品声明对同一路径给出了冲突的读写权限，`build()` 会直接报错。

有三条红线在任何情况下都不会放开：

- **限制根目录和特殊文件系统**：不能把整个 `/` 加入白名单，也不能授权 `/proc`、`/dev` 或这两个目录下的路径。
- **不自动暴露数据根目录**：`cfg.env.home`（里面存着带 `api_key` 的 `config.json`）和 `cfg.env.home_contexts` 永远不会自动挂进沙箱。
- **产品缓存按实例隔离**：以 OpenCode 为例，沙箱下会为每个 `Agent` 在 `home_cache / "opencode"` 下分配一个专属子目录并标记为 `owned=True`。它由 `build()` 创建，供该实例存放临时配置和 XDG 状态，退出时随 `agent.close()` 彻底删除，既不污染你的代码仓库，也不会和并发运行的其他 `Agent` 冲突。

> [!NOTE]
> `host` 模式不启动 `bwrap`，也不会在 `build()` 时扫描沙箱依赖路径。它适合完全受信任的本地开发环境，但不提供文件系统和进程隔离。

---

## 环境变量：配置层次与生效范围

### 蓝图初值、运行期常驻值与单条命令覆盖

环境变量最容易互相串味：给某条命令加了一个临时变量，结果影响了后面所有调用；或者在测试里改了变量，顺手污染了整个 Python 进程。AgentRig 把环境变量拆成三层，作用范围互不重叠：

| 层次 | 设置方法 | 作用范围 | 复制 `cfg.builder` 派生时是否保留 |
| --- | --- | --- | --- |
| 初始蓝图变量 | `builder.env.env_vals({...})` | 保存在 `cfg.builder.env` 中，作为整个 `Agent` 的初始环境 | 保留 |
| 运行期常驻变量 | `agent.cfg.env.setEnv` / `updateEnv` / `unsetEnv` | 仅对当前 `Agent` 后续所有执行生效 | 不保留 |
| 单条命令覆盖 | `agent.exe.execute(..., env={...})` | 仅对这一条子进程生效 | 不保留 |

### `host` 与 `sandbox` 的初始环境

`sandbox` 聚焦文件系统隔离。`host` 和 `sandbox` 均从当前进程 `os.environ` 的一份拷贝起步，再叠加 `env_vals`、产品与 CLI 工具的必要变量。任何修改都不会改动宿主机的 `os.environ`。在 `sandbox` 模式下，`Execution.buildCommand()` 还会将 `PATH` 中已存在的目录（及其解析后的真实路径，跳过 `/`、`/proc`、`/dev`、`Path.home()` 及已被父目录覆盖或已声明可写的路径）自动以只读方式挂载。

### OpenCode 到哪里找配置？

在 Linux 上，OpenCode 按 [XDG 目录规范](https://specifications.freedesktop.org/basedir-spec/latest/)查找配置、数据、缓存和状态。这些环境变量名由应用约定。例如 `XDG_CONFIG_HOME` 决定 OpenCode 去哪里找配置，和 AgentRig 存放全局蓝图的 `EnvConfigBuilder.HOME` 是两件事。

沙箱启动 OpenCode 时，`OpenCodeHarness` 为本轮指定独立的 `HOME`、`XDG_CONFIG_HOME`、`XDG_DATA_HOME`、`XDG_CACHE_HOME`、`XDG_STATE_HOME` 和 `TMPDIR`。宿主机登录成功不代表沙箱能看到同一份登录信息。要使用指定配置文件，显式提供 `OPENCODE_CONFIG`；要单独指定会话数据库，使用 `OPENCODE_DB` 并为它准备专用目录。

```python
import os
from pathlib import Path
from agentrig import AgentConfigBuilder

config = Path("ci/opencode.json").resolve(strict=True)
builder = (AgentConfigBuilder().harness.name("opencode")
           .env.mode("sandbox")
           .env.env_vals({"PATH": os.environ["PATH"], "OPENCODE_CONFIG": str(config)}))
```

`PATH` 让工厂找到可执行程序。工厂会把指定的配置文件按原路径只读授权；文件引用的外部插件及其他命令依赖仍需分别授权。**告诉程序文件在哪和允许它读取文件是两步。** `Prompt` 中的附件不会扩大沙箱权限。OpenCode CLI 通过原始路径读取附件，使用沙箱时须确保它能访问该路径。

### 更新常驻环境与覆盖单条命令

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder

builder = AgentConfigBuilder.default().env.workspace(Path.cwd())
with Agent(builder) as agent:
    agent.cfg.env.setEnv("APP_ENV", "staging")
    agent.cfg.env.updateEnv({"CI": "1", "LOG_LEVEL": "info"})

    # 只读快照，后续 unsetEnv 不会改掉它
    snapshot = agent.cfg.env.getEnv()

    # 只对这一条命令生效，不会写进常驻环境
    probe = agent.exe.execute(
        ["git", "status", "--short"],
        timeout=10,
        env={"GIT_PAGER": "cat"},
    )
    agent.cfg.env.unsetEnv("LOG_LEVEL")
```

---

## 命令执行：通过 `agent.exe` 复用运行环境

第 02 章里，Agent 说自己查明了三条测试失败的原因。现在只想知道修复后测试是否能过，脚本可以直接在同一工作区跑命令。以下沿用上面的 `builder`，假设当前 Python 环境已安装 pytest。

```python
import sys
from agentrig import Agent, Status

with Agent(builder) as agent:
    check = agent.exe.execute(
        [sys.executable, "-m", "pytest", "-q"],
        timeout=30,
        on_stdout=lambda line: print(line, end=""),
        on_stderr=lambda line: print(line, end=""),
    )
    if check.status is not Status.SUCCEEDED:
        print(check.status.name, check.returncode, check.error or check.stderr)
```

`agent.exe.execute(...)` 只执行给定命令，返回 `ExecutionResult`，不调用模型，也不会把输出写入对话。自然非零退出为 `FAILED`，保留 `returncode`。这里的 30 秒只限制这条命令。若还想让模型解释失败日志，再用 `agent.run(ctx, prompt)` 发起一轮会话，将需要的输出显式放入请求。

---

上一篇：[02. 执行、流式输出与取消](02-execution.md) ｜ 下一篇：[04. 上下文、持久化与跨产品切换](04-context.md)
