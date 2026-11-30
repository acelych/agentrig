# `agentrig` 使用指南

本文面向使用或扩展 `agentrig` 的开发者，带你从 5 分钟跑通第一轮调用开始，逐步掌握配置管理、沙箱执行、流式／异步观测、上下文组织、产品切换以及接入新 Harness 的完整用法。

> [!NOTE]
> 本文所有示例均对齐当前独立包的设计基线，完整契约见 [AGENT.md](AGENT.md)，结构模型见 [agent-class-model.mmd](mmds/agent-class-model.mmd)。

---

## 一、快速开始：5 分钟跑通第一轮

使用 `agentrig` 只需要认识四个核心对象：

- **`AgentConfigBuilder`**：拼装静态配置（模型供应商、全局默认、执行产品、模型、沙箱目录与权限）。
- **`Agent`**：真正干活的执行主体，支持 `with Agent(builder) as agent:` 上下文管理，构造时冻结配置、拉起对应产品与常驻执行设施（`agent.exe`）。
- **`AgentContext`**：由你通过 `AgentContext()` 直接创建并持有的对话上下文，包含常驻设定与有序轮次列表。
- **`AgentResult`**：单次调用的执行回执（状态为闭合枚举 `AgentResultStatus`），说明是否到达正常完成态、输出了什么、新增了哪些轮次。

### 极简开箱用法（已配置全局默认时）

当 `~/.agents/agentrig/config.json` 已设置 `default_harness` 与 `default_model` 时，一次性无状态调用只需两行：

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext

with Agent(AgentConfigBuilder.default()) as agent:
    result = agent.run(AgentContext(), "帮我总结这段日志的关键错误")
    print(result.text)
```

### 显式选择模型与沙箱的完整起步示例

```python
from pathlib import Path
from agentrig import (
    Agent,
    AgentConfigBuilder,
    AgentContext,
    ProviderConfigBuilder,
)

# 1. 从默认目录 (~/.agents/agentrig/config.json) 静态读取已保存的 provider，不顺带注入全局默认
providers = {p.name: p for p in AgentConfigBuilder.getProviderList()}
provider = providers["my-provider"]
models = ProviderConfigBuilder.getProvidedModelList(provider)
selected_model = models[0]  # /models 只提供身份，不声明推理强度

# 2. 拼装配置并用 with 管理 Agent 生命周期
builder = (
    AgentConfigBuilder()
    .provider.providers([provider])
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"], "requestTimeout": 60})
    .env.mode("sandbox")
    .env.workspace(Path("./workspace"))
    .model(selected_model)
)

with Agent(builder) as agent:
    # 3. 直接创建上下文并发起任务（支持字符串、(正文, 文件) 或 (正文, 文件, 技能名)）
    ctx = AgentContext()
    ctx.persist.system.meta = "你是严谨的代码审查助手，回答简洁并给出文件与行号。"

    result = agent.run(ctx, "检查当前工作区的 README 和核心模块，列出最值得关注的问题")
    if result.complete:
        print(result.text)
    else:
        print(f"执行未完成: status={result.status.value}, error={result.error}")
# 退出 with 自动调用 agent.close() 回收执行资源（不会删除 ctx）
```

---

## 二、核心组件逐个上手

### 2.1 配置构建与模型发现

静态配置集中在 `AgentConfigBuilder` 及其三个子构建器（`env`、`harness`、`provider`）上。它们遵循一套统一的直觉：**目标配置需要什么字段，对应子构建器就提供同名方法——无参调用读取当前值，传参调用写入并返回根 `AgentConfigBuilder`**，因此可以顺畅链式拼接。

先区分四类常见持久化／默认入口，避免混淆：

| 你想做什么 | 调用入口 | 读写位置 / 说明 |
| --- | --- | --- |
| 读取全局默认配置 | `AgentConfigBuilder.default()` | 只读 `~/.agents/agentrig/config.json`（由 `./scripts/config.py` 维护） |
| 只读取已保存的 provider | `AgentConfigBuilder.getProviderList(home=None)` | 只读 `(home 或 ~/.agents/agentrig)/config.json` 的 `provider_config` |
| 保存／恢复整份 Builder 蓝图 | `builder.save(path)` / `AgentConfigBuilder.load(path)` | 读写你指定的任意 JSON 文件，含 `env`/`harness`/`provider`/`model` 全部静态字段 |
| 导入某产品本机安装默认配置 | `builder.harness.default(target)` | 读取该产品本机真实配置并按覆盖语义写入 Builder（`OpenCode` 会清空自定义 `provider`） |
| 保存／列举／加载历史对话 | `ctx.save(dir)` / `AgentContext.listContexts(dir)` / `AgentContext.load(id, dir)` | 直接按你传入的目录（如 `agent.cfg.env.home / "contexts"`）存取，无需先构造 `Agent` |

#### 加载、校验与派生配置

```python
from agentrig import AgentConfigBuilder, ProviderConfigBuilder
from agentrig.harness import OpenCodeHarnessFactory

# 从默认目录 (~/.agents/agentrig/config.json) 读取全局默认静态配置
base = AgentConfigBuilder.default()

# 若只想取某个已保存的 provider 资源而不加载全局默认，可调用静态方法：
saved_providers = AgentConfigBuilder.getProviderList()

# 构建前直接传入 ProviderSpec 校验网关连通性与拉取模型列表，无需先构造 Agent 或拆包 api_key
spec = base.provider.providers()["my-provider"]
ok = ProviderConfigBuilder.verified(spec)
models = ProviderConfigBuilder.getProvidedModelList(spec)

# 从已配置的自述模型选择声明过的强度，再验证远端模型身份
chosen = spec.models[0].selectEffect("high")
if not ProviderConfigBuilder.verified(spec, chosen):
    raise ValueError("模型身份不在远端列表中")

# 从同一份基础蓝图派生出多个互不干扰的配置（高层显式设置覆盖全局默认）
readonly_builder = (
    AgentConfigBuilder(base)
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"]})
    .env.mode("sandbox")
    .env.paths([("./repo", False)])   # 只读授权；未设 workspace 时自动分配专属临时目录
    .model(chosen)
)

# harness.name 既支持字符串，也支持直接传入已导出的 Factory 类
opencode_builder = (
    AgentConfigBuilder(base)
    .harness.name(OpenCodeHarnessFactory)
    .harness.options({"permissions": {"*": "allow"}})  # 非交互模式下禁止 "ask"
    .env.mode("sandbox")
    .env.workspace("./work-dir")      # 显式工作区天然可读写，无需重复写入 paths
    .model(chosen)
)

# 若想显式读取本机 OpenCode 的真实安装默认配置并注入 Builder：
# 注意覆盖语义：OpenCodeHarnessFactory.default 会清空 provider 以切换到本机配置；
# 如需在其默认选项基础上叠加自定义 provider/model，在 .harness.default(...) 之后继续链式覆盖即可。
opencode_local_default = AgentConfigBuilder().harness.default(OpenCodeHarnessFactory)
```

此例要求 `spec.models[0]` 已自述支持 `high`。标准 `/models` 候选只有身份，`verified` 只核对 provider／API 格式／模型名，不证明推理能力或传输支持；选定 effect 必须属于 ModelSpec 自述的 effects，具体 Factory 还会校验能否传输该 effect。`harness.name(value)` 在有效产品变化时自动清空旧 options，同名保留，非法名称或未导出类不改变状态。

> [!TIP]
> `AgentConfigBuilder(base)` 会复制所有静态构建输入（含 `env.home`），不会修改原 `base`。你可以放心地以一份公共基线派生任意多个不同角色的配置。

#### 保存与加载完整 Builder 蓝图（`save(path)` / `load(path)`）

`builder.save(path)` 与 `AgentConfigBuilder.load(path)` 用于把**一整份 Builder 蓝图**（包含 `env`、`harness`、`provider`、`model` 全部静态字段）存取到任意指定文件路径，与 `~/.agents/agentrig/config.json`（全局默认配置库）相互独立：

```python
from pathlib import Path
from agentrig import AgentConfigBuilder, ApiFormat, ProviderSpec

provider = ProviderSpec(
    name="my-provider",
    api_format=ApiFormat.OPENAI_COMPATIBLE,
    gateway="https://gateway.example/v1",
    api_key="sk-...",
)
blueprint = (
    AgentConfigBuilder()
    .provider.providers([provider])
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"]})
    .env.workspace(Path("./workspace"))
    .env.mode("sandbox")
)

# 将完整蓝图原子保存到指定文件（权限 0600，不改动 ~/.agents/agentrig/config.json）
blueprint.save("./presets/reviewer.json")

# 从指定文件完整还原 Builder（含 env/harness/provider/model 全部字段）
restored = AgentConfigBuilder.load("./presets/reviewer.json")
```

如需维护全局默认的 `~/.agents/agentrig/config.json`（供 `AgentConfigBuilder.default()` 与 `getProviderList()` 读取），可使用仓库自带的交互式配置工具 `./scripts/config.py`。

---

### 2.2 查看生效配置与安全派生新 Agent

将 `Builder` 传入 `Agent(builder)` 时，内部会按 `harness.name()` 解析对应的 `HarnessFactory`、调用其 `validate(builder)` 做完整静态检查（缺少字段、不支持的 `model.effect` 或非交互禁止的 `"ask"` 权限都会在此直接报错，且不泄露凭据值）、自动合并该产品自身运行所需的原路径白名单（`getRequiredPaths`）进 `runtime_paths`，最终冻结成 `agent.cfg`（`AgentConfig`）。

`EnvConfig` 清晰区分**冻结的用户配置字段**（与 `EnvConfigBuilder` 1:1 同名同义）与**运行期实际生效状态**（统一 `runtime_*` 前缀）：

```python
# 用户配置（与 Builder 严格 1:1 同名同义）
print("AgentRig 数据目录 home:", agent.cfg.env.home)
print("用户配置的 workspace:", agent.cfg.env.workspace)      # 未指定时为 None
print("用户声明的白名单 paths:", agent.cfg.env.paths)
print("用户声明的初始 env_vals:", agent.cfg.env.env_vals)

# 运行期实际生效状态（AgentConfig 唯一运行权威）
print("实际工作区 runtime_workspace:", agent.cfg.env.runtime_workspace)
print("是否自动分配临时目录:", agent.cfg.env.owns_workspace)
print("最终白名单 runtime_paths(含产品自动合并项):", agent.cfg.env.runtime_paths)
print("当前固定模型:", agent.cfg.model().format())
```

当你想基于一个正在使用的 `Agent` 派生另一个不同模型、不同工作区或不同执行产品的新 `Agent` 时，调用 `agent.cfg.toBuilder()`：

```python
next_builder = (
    agent.cfg.toBuilder()
    .harness.name("opencode")
    .harness.options({"permissions": {"*": "allow"}})  # 切换产品时显式设置对应选项
    .model(other_model)
)
with Agent(next_builder) as next_agent:
    ...
```

`toBuilder()` 直接 1:1 还原 `home`、`workspace`、`paths`、`env_vals`、`mode` 等干净用户配置，自动剥离上一个 `Agent` 的临时目录句柄、产品自动附加路径（`runtime_paths`）和运行期动态环境变量（`runtime_env_vals()`），跨产品派生干净无残留。

---

### 2.3 运行控制、流式／异步观测与常驻执行环境

`Agent` 在构造时同步建立 `Harness` 与常驻的 `agent.exe`（`Execution`），三者生命周期一致：构造时就绪，跨多次调用持续存在，退出 `with` 或调用 `close()` 时统一回收。

#### 常驻环境变量与同沙箱命令执行

运行期动态环境变量统一归口 `agent.cfg.env`（`runtime_env_vals()` / `setEnv` / `updateEnv` / `unsetEnv`）维护；`agent.exe` 不持有配置状态，每次 `execute(...)` 实时读取 `agent.cfg.env.runtime_*`：

- `sandbox` 模式下，运行期环境变量仅由 `env_vals` 与最小安全实现值初始化；
- `host` 模式下，基于当前进程环境副本初始化，**绝不修改宿主机 `os.environ`**；
- 调用方可以随时用 `agent.cfg.env.setEnv` / `updateEnv` / `unsetEnv` 调整常驻变量，也可以用 `agent.exe.execute(..., env=..., on_stdout=..., on_stderr=...)` 在完全相同的沙箱白名单内跑一条确定性命令，且单条命令的 `env` 不会污染常驻表。

```python
from pathlib import Path
from agentrig import Agent, AgentContext

with Agent(readonly_builder) as agent:
    # 1. 维护跨 run 生效的常驻沙箱环境变量（唯一权威归口 agent.cfg.env）
    agent.cfg.env.setEnv("APP_ENV", "staging")
    agent.cfg.env.updateEnv({"TRACE_ID": "req-42", "CI": "1"})

    # 2. 在同一沙箱白名单和工作区内运行一条确定性检查命令
    probe = agent.exe.execute(
        ["git", "status", "--short"],
        timeout=10,
        env={"GIT_PAGER": "cat"},  # 仅作用于本条命令
    )
    if probe.status != "exited" or probe.returncode != 0:
        raise RuntimeError(probe.error or probe.stderr)

    # 3. 连续发起多轮任务（共享工作区与常驻环境变量）
    ctx = AgentContext()
    r1 = agent.run(ctx, "先梳理模块结构")
    r2 = agent.run(ctx, "基于刚才的梳理，整理一份改造清单写入 work-plan.md")

    # 4. 如果未显式指定 workspace，关闭前可将专属临时工作区完整导出
    exported = agent.copyWorkspace(Path("./out/plan-workspace"))
```

#### 流式观测（`stream`）与异步调用（`arun` / `astream`）

当你想实时观察 Agent 每一步的思考、回答与工具执行进度，或在 `asyncio` 服务中并发调度多个 Agent 时，直接使用 `stream` / `arun` / `astream`。

流式输出采用 **Turn 完成级**粒度：每当模型完成一段 `Reasoning` / `Answer` 或一条 `ToolCall`，`Agent` 就在调用方线程安全追加到 `ctx.turns` 并实时 `yield` 该 `TurnContext` 实例，最后 `yield` 权威 `AgentResult`（无需学习第二套事件类）：

```python
from contextlib import closing
from agentrig import AgentResult, Answer, Reasoning, ToolCall

# 同步流式观察；提前退出时 closing 会关闭迭代器
with closing(agent.stream(ctx, "排查失败的单测并修复")) as stream:
    for item in stream:
        if isinstance(item, Reasoning):
            print(f"[思考] {item.content}")
        elif isinstance(item, ToolCall):
            print(f"[工具] {type(item).__name__} status={item.status.value}")
        elif isinstance(item, Answer):
            print(f"[回复] {item.content}")
        elif isinstance(item, AgentResult):
            print(f"[结束] status={item.status.value}, turns={item.turns}")
```

```python
import asyncio
from contextlib import aclosing

# 异步单次调用与异步流式观察
async def run_async(agent, ctx):
    result = await agent.arun(ctx, "先做一轮快速预检")

    async with aclosing(agent.astream(ctx, "继续执行深度排查")) as stream:
        async for item in stream:
            if isinstance(item, ToolCall):
                print("实时工具:", type(item).__name__, item.status.value)
            elif isinstance(item, AgentResult):
                return item
```

调用方负责消费或关闭流。正常迭代至末尾会产出 `AgentResult` 并释放运行锁；有意放弃结果而提前 `break`、`return` 或因异常离开时，使用上面的 `closing`／`aclosing`，或显式调用 `stream.close()`／`await stream.aclose()`。单独的 `break` 不保证关闭仍被引用的迭代器。关闭已开始但尚未完成的流会请求取消、等待收尾、保留已产生的轮次并释放运行锁，但不产出末尾的 `AgentResult`。需要权威的取消／失败结果时，调用 `agent.cancel()` 后继续消费流直至终态 `AgentResult`，不要关闭流。等待异步流的 Task 被取消时也会请求取消并等待收尾；若 Task 在循环体中被取消，使用 `aclosing` 确保流同样被关闭。

#### 中断取消与安全关闭

- **中断运行**：在另一个线程调用 `agent.cancel()`（或在异步任务中取消 `arun`/`astream`），常驻 `agent.exe` 请求终止当前活动进程；已产生的部分轮次保留在 `ctx.turns` 中。需要结果时继续消费流并检查实际 `AgentResult.status`；下一次调用会复位取消标记。
- **互斥保护**：同一个 `Agent` 实例或同一个 `AgentContext` 都不允许重叠运行；`Agent` 运行中再次调用 `run`/`stream`/`arun`/`astream`、`close()` 或 `tokenUsage()` 会立即抛出 `RuntimeError`；上下文正在被任意 `Agent` 运行时调用 `ctx.save(directory)` 同样抛出 `RuntimeError`。
- **前置校验不污染上下文**：`run`/`stream`/`arun`/`astream` 会在追加新 `Prompt` 之前先完成结构校验与 `Serializer.serialize` 投影检查；若文件缺失、技能未注册或当前产品不支持上下文结构（`UNSUPPORTED`），`ctx.turns` 保持原样不变（`result.added_turn_ids == ()`），你可以直接修正输入或切换产品重试。
- **隔离边界**：沙箱仅执行**原路径白名单隔离，不做虚拟路径映射**，因此沙箱内看到的路径与宿主机原路径完全一致。
- **可重试关闭**：`with` 退出或显式 `agent.close()` 依次关闭 `Harness`、常驻 `agent.exe` 并清理自有临时工作区；如果中途释放失败，异常向外传播并保留剩余句柄（`__exit__` 不吞异常），禁止新调用但允许再次 `agent.close()` 重试，全部释放成功后幂等。

---

### 2.4 上下文管理与运行结果审计

`AgentContext` 是由调用方通过 `AgentContext()` 创建并完全自主掌控的独立对象，与 `Agent` 生命周期解耦——关闭 `Agent` 不会删除、修改或作废你的 `AgentContext` 及其持久化文件；目录存取（`save(directory)` / `AgentContext.load(id, directory)` / `AgentContext.listContexts(directory)`）直接挂在 `AgentContext` 上，按显式目录路径读写，**无需先启动一个活 `Agent` 就能列举或加载历史会话**。

#### 常驻设定与单轮输入

`AgentContext` 分为两部分：

1. **`persist`（常驻上下文）**：
   - `persist.system`：`meta`（系统提示词）、`tools`（工具使用说明）、`skills`（`skill_name -> (skill_cue, Path)` 技能索引）。
   - `persist.project`：`texts`（项目背景文本列表）、`files`（项目参考文件列表，默认已包含相对路径 `AGENTS.md` 与 `CLAUDE.md`，缺失时由 `Serializer` 静默跳过）。
2. **`turns`（有序轮次列表）**：普通的 `list[TurnContext]`，包含显式子类：
   - `Prompt`（本轮文本 `content`、附件 `files` 与本轮指定技能名列表 `skills`）
   - `Reasoning`（模型推理 `state: ReasoningState` 与 `content`）
   - `Answer`（模型输出文本 `content`）
   - `ToolCall`（完整的调用-响应对，包含 **8 个标准子类**：`ReadToolCall`、`WriteToolCall`、`EditToolCall`、`GrepToolCall`、`GlobToolCall`、`BashToolCall`、`WebFetchToolCall`、`SubagentToolCall`，以及按 `harness_name` 保留产品专属工具的 `CustomToolCall`）

```python
from pathlib import Path
from agentrig import (
    AgentContext,
    BashToolCall,
    EditToolCall,
    Prompt,
    ReadToolCall,
    ToolStatus,
    WriteToolCall,
)

ctx = AgentContext()

# 1. 设置常驻指导、技能索引与参考材料
ctx.persist.system.meta = "回答必须基于日志或源码事实，标明具体文件路径和行号。"
ctx.persist.system.skills["triage"] = ("502 故障排查清单", Path("./skills/triage.md"))
ctx.persist.project.files.append(Path("./repo/ARCHITECTURE.md"))

# 2. 传入 Prompt 的几种等价方式（支持指定本轮引用的 skills）
r1 = agent.run(ctx, "先看整体架构")
r2 = agent.run(ctx, ("结合这份日志定位 502 根因", [Path("./logs/1400.log")], ["triage"]))
r3 = agent.run(ctx, Prompt("继续核查连接池配置", files=[Path("./repo/pool.py")], skills=["triage"]))

# 3. 读取 AgentResult，并凭 added_turn_ids 精准审查本轮新增动作与工具状态
print(f"状态={r3.status.value}, 完成={r3.complete}, 本轮新增轮次数={r3.turns}")
new_turns = [t for t in ctx.turns if t.id in r3.added_turn_ids]
for turn in new_turns:
    if isinstance(turn, EditToolCall):
        print(f"编辑 {turn.path}:{turn.line}")
    elif isinstance(turn, WriteToolCall):
        print(f"写入 {turn.path} (existed={turn.existed})")
    elif isinstance(turn, BashToolCall):
        print(f"命令 `{turn.command}` -> exit={turn.exit_code}, status={turn.status.value}")
    elif hasattr(turn, "status") and turn.status in (ToolStatus.FAILED, ToolStatus.REJECTED):
        print(f"工具异常: {type(turn).__name__} -> {turn.error}")

# 4. 观测 token 占用，并用普通列表操作裁剪上下文
tokens = agent.tokenUsage(ctx)  # 与实际发送给模型的投影口径一致；无法精确统计时返回 None
if tokens is not None and tokens > 60_000:
    ctx.turns = [
        t for t in ctx.turns
        if not (isinstance(t, ReadToolCall) and len(t.content) > 10_000)
    ]

# 5. 显式持久化与跨进程恢复（显式传入上下文目录，如 agent.cfg.env.home / "contexts"，无需依赖活体 Agent）
ctx_dir = agent.cfg.env.home / "contexts"
ctx.save(ctx_dir)
all_ids = AgentContext.listContexts(ctx_dir)
restored = AgentContext.load(ctx.id, ctx_dir)
```

> [!IMPORTANT]
> - 所有公开路径入口接受 `str | Path` 并按原样保存，不做隐式 `expanduser` 或 `resolve`；相对路径在投影时由 `Serializer` 以 `cfg.env.runtime_workspace` 为基点解释，且实际读写权限仍受 `EnvConfig.runtime_paths` 白名单约束。
> - `Prompt.skills` 中的技能名必须存在于 `ctx.persist.system.skills` 中，未注册技能名会在执行前 `serialize` 时立即失败，且不向 `ctx.turns` 追加脏 `Prompt`；目标产品若无原生附件或技能槽位，`Serializer` 会确定性地将路径与技能引用拼接进投影文本。
> - **标准 `ToolCall` 与跨产品复用边界**：8 个标准子类定义各工具的统一语义（例如 `BashToolCall` 约定 `input=None` 表示无 stdin，空串 `""` 与无 stdin 等价，因此常规命令可在 `native` 与 `opencode` 之间无损互通）。若历史中包含目标产品协议本身无法无损表达的字段（如 OpenCode 不支持非空 `BashToolCall.input` 或独立 `stderr`、Native 不支持非 `run_command` 工具或含 `workdir` 的命令，或包含另一产品的 `CustomToolCall`），所选产品的 `Serializer` 会在执行前返回 `AgentResultStatus.UNSUPPORTED`，不会静默删改或污染你的上下文。

---

### 2.5 进阶：查询产品能力与扩展新 Harness

普通调用方大多只需要 `agentrig` 根包导出的类。当你需要查询产品自带模型，或接入新的执行产品时，可以使用 `agentrig.harness` 提供的扩展契约。

#### 免启动查询产品能力

```python
from agentrig.harness import OpenCodeHarnessFactory

# 获取产品或本机安装配置自带的模型候选（不启动运行会话）
product_models = OpenCodeHarnessFactory.getProvidedModelList()

# 查询该产品是否支持下游命令工具（None 表示不支持，映射表示所需选项）
tool_options = OpenCodeHarnessFactory.getHarnessOptions()
```

#### 在执行包中接入新产品

`AgentConfigBuilder.build()` 只检查 `agentrig.harness.__all__` 中导出的具体 `HarnessFactory` 子类并按 `name` 精确匹配。接入新产品须在该包内成套实现产品类并从包 `__all__` 导出其 Factory；本轮没有外部插件、entry point 或动态挂载契约：

```python
from agentrig.harness import (
    Harness,
    HarnessContext,
    HarnessFactory,
    HarnessSerializer,
)

class CustomContext(HarnessContext): ...

class CustomSerializer(HarnessSerializer):
    def serialize(self, context, workspace): ...
    def deserialize(self, source):
        # 按 source 内部游标增量译出新增 list[TurnContext]，天然幂等
        ...
    def tokenUsage(self, context, unit="tokens"): ...

class CustomHarness(Harness):
    def _run(self, execution, context, result, on_turn=None):
        # 通过传入的 execution.execute(..., on_stdout=...) 驱动外部进程，
        # 将原生输出写入 context 后调 self.serializer.deserialize(context) 经 on_turn 推出，
        # 按会话真实完成态更新 result（AgentResultStatus）
        ...
        return result

class CustomHarnessFactory(HarnessFactory):
    name = "custom-product"

    @classmethod
    def validate(cls, builder):
        """说明本产品必需的 provider、model、options（非交互拒绝 ask、诚实校验 effect）及环境要求。"""
        ...

    @classmethod
    def default(cls, builder):
        # 显式读取该产品在本机的真实默认配置并注入 builder
        ...

    @classmethod
    def getProvidedModelList(cls):
        return ()

    @classmethod
    def getHarnessOptions(cls):
        return {}

    @classmethod
    def getRequiredPaths(cls, env_vals):
        # 声明产品运行所需的解释器、可执行文件或资源原路径，build() 时自动并入 runtime_paths
        return ()

    @classmethod
    def createHarness(cls, config):
        return CustomHarness(config, CustomSerializer())
```

---

## 延伸阅读

- 想了解这套接口背后的软件本体论、五种对象范畴与设计模式取舍，请阅读 [设计哲学与设计模式](PHILOSOPHY.md)。
- 想查阅完整契约、边界条件、错误语义与 UML 类图，请阅读 [Agent 执行包](AGENT.md) 与 [agent-class-model.mmd](mmds/agent-class-model.mmd)。
- 从旧包名迁移到独立入口时，请阅读 [独立包迁移说明](MIGRATION.md)。
