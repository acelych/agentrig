# 03. 工作区、环境变量与沙箱

> 完整签名与资源规则见手册：[02. 配置值与模型规格](reference/02-config-values.md) 与 [03. 运行时与执行设施](reference/03-runtime.md)。

让模型执行本地命令，绕不开四个现实问题：它能在哪个目录里写文件、还能看到哪些外部文件、能读到哪些环境变量，以及任务结束后临时文件谁来清理。

AgentRig 在隔离上坚持两条简单的原则：

1. **原路径白名单**：沙箱内看到的路径和宿主机保持一致，不做虚拟路径映射。模型报出 `/srv/repo/app.py:42` 报错时，你在宿主机上打开的就是同一个路径。
2. **失败即停止**：选择 `"sandbox"` 模式时，如果宿主机缺少 `bwrap` 或者路径权限冲突，直接报错，绝不悄悄退回到 `"host"` 模式。

---

## 工作区模式：临时目录与既有目录

工作区默认可读写，有两种用法：

| 模式 | 配置方式 | 谁负责清理 | 适用场景 |
| --- | --- | --- | --- |
| 自动临时工作区 | 不调 `env.workspace()`，或传入 `None` | `Agent` 在构建配置时自动创建，退出 `with` 或调用 `close()` 时删除 | 一次性分析或生成草稿，不想弄脏现有仓库 |
| 显式工作区 | `builder.env.workspace("./repo")` | 调用方自己负责，`agent.close()` 绝不会删你的目录 | 直接在现有项目目录上读代码、改代码 |

使用自动临时工作区时，如果在关闭前需要保留生成的文件，可以调用 `agent.copyWorkspace(destination)` 完整导出：

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext

builder = (
    AgentConfigBuilder.default()
    .env.mode("sandbox")
    .env.paths([(Path("./source-repo"), False)])  # 参考仓库只读挂载
)

with Agent(builder) as agent:
    ctx = AgentContext()
    agent.run(ctx, "通读 ./source-repo，在当前工作区生成一份重构方案 plan.md")
    exported = agent.copyWorkspace(Path("./out/refactor-plan"))
```

为了防止误操作，如果 `destination` 与临时工作区重合或互相包含，`copyWorkspace` 会直接报错；如果工作区原本就是你自己传入的目录，它会发出告警并返回 `None`，不做复制。

---

## 管理环境变量的三层作用域

环境变量最容易互相串味：给某条命令加了一个临时变量，结果影响了后面所有调用；或者在测试里改了变量，顺手污染了整个 Python 进程。AgentRig 把环境变量拆成三层，作用范围互不重叠：

| 层次 | 设置方法 | 作用范围 | 复制 `cfg.builder` 派生时是否保留 |
| --- | --- | --- | --- |
| 初始蓝图变量 | `builder.env.env_vals({...})` | 保存在 `cfg.builder.env` 中，作为整个 `Agent` 的初始环境 | 保留 |
| 运行期常驻变量 | `agent.cfg.env.setEnv` / `updateEnv` / `unsetEnv` | 仅对当前 `Agent` 后续所有执行生效 | 不保留 |
| 单条命令覆盖 | `agent.exe.execute(..., env={...})` | 仅对这一条子进程生效 | 不保留 |

除此之外，不同隔离模式的初始环境起点不同：

- **`host` 模式**：从当前进程 `os.environ` 的一份拷贝起步，再叠加 `env_vals`。任何修改都不会改动宿主机的 `os.environ`。
- **`sandbox` 模式**：从空字典 `{}` 起步，只包含你显式写入的 `env_vals`，宿主机上的无关密钥和代理变量不会泄漏进去。

```python
with Agent(builder) as agent:
    agent.cfg.env.setEnv("APP_ENV", "staging")
    agent.cfg.env.updateEnv({"CI": "1", "LOG_LEVEL": "info"})

    # 线程安全的只读快照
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

## `sandbox` 模式的路径白名单

在 Linux 上将 `builder.env.mode("sandbox")` 打开后，所有命令都会经过 `bwrap` 启动，开启独立的 user、pid、ipc、uts 命名空间并清除全部 capabilities。

你不需要自己去查动态链接库或 CA 证书在哪里，路径授权分成两部分自动汇聚：

1. **你声明的业务路径**：通过 `builder.env.paths([(path, writable), ...])` 指定。`False` 表示只读挂载，`True` 表示可写挂载。工作区本身自动可写，不需要重复列出。
2. **产品需要的系统路径**：在 `sandbox` 模式下调用 `build()` 时，会自动向所选 `HarnessFactory` 查询运行所需的只读依赖（如解释器、共享库、DNS 与证书）以及产品专属缓存目录，合并进生效的 `cfg.env.paths`。如果你的声明和产品声明对同一路径给出了冲突的读写权限，`build()` 会直接报错。

有三条红线在任何情况下都不会放开：

- **禁止挂载 `/`、`/proc`、`/dev` 及其子路径**：作为显式白名单传入时直接拒绝。
- **不自动暴露数据根目录**：`cfg.env.home`（里面存着带 `api_key` 的 `config.json`）和 `cfg.env.home_contexts` 永远不会自动挂进沙箱。
- **产品缓存按实例隔离**：以 OpenCode 为例，沙箱下会为每个 `Agent` 在 `home_cache / "opencode"` 下分配一个专属子目录并标记为 `owned=True`。它由 `build()` 创建，供该实例存放临时配置和 XDG 状态，退出时随 `agent.close()` 彻底删除，既不污染你的代码仓库，也不会和并发运行的其他 `Agent` 冲突。

> [!NOTE]
> `host` 模式不启动 `bwrap`，也不会在 `build()` 时扫描沙箱依赖路径。它适合完全受信任的本地开发环境，但不提供文件系统和进程隔离。

---

## 在同一套边界内直接执行命令

`agent.exe` 是当前 `Agent` 持有的 `Execution` 实例，每次执行都会即时读取 `agent.cfg.env` 里的工作区、白名单和环境变量。如果业务代码在调用大模型之前或之后，想在完全相同的隔离环境里先跑一次确定性检查（比如 `git diff --check` 或单元测试），可以直接复用它：

```python
from agentrig import Status

check = agent.exe.execute(
    ["python", "-m", "pytest", "-q"],
    timeout=30,
    on_stdout=lambda chunk: print(chunk, end=""),
    on_stderr=lambda chunk: print(chunk, end=""),
)
if check.status is not Status.SUCCEEDED:
    raise RuntimeError(check.error or check.stderr)
```

此处采用[待迁移的 `Status` 契约](../AGENT.md#31a-统一执行状态)：命令正常退出 `0` 才可能成功；自然非零退出为 `FAILED`，保留 `returncode`。这里的 `timeout` 只约束单次命令，Agent 不设总超时。

---

上一篇：[02. 执行、流式输出与取消](02-execution.md) ｜ 下一篇：[04. 上下文、持久化与跨产品切换](04-context.md)
