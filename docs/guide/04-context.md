# 04. 上下文、持久化与跨产品切换

> 完整字段与工具类型见手册：[04. 上下文与轮次模型](reference/04-context-turns.md)。

`AgentContext` 由你创建和持有。无论选用哪个 Harness，`agent.run(ctx, prompt)` 都在原 `ctx` 上继续，关闭 `Agent` 后历史仍在。想保留当前进度，可以在运行前 `ctx.save()`；想单独试一条分支，可以把 `ctx.fork()` 的结果传给 Agent。

因为足够纯粹，它可以做三件很实用的事：分层管理背景材料、不启动 `Agent` 直接读写历史、以及把同一份对话中途交给另一个产品继续往下做。

---

## 压缩历史与继续工作

OpenCode 自动压缩后，`ctx.turns` 会追加 `Compaction`，旧历史仍保留。它的 `content` 是会话摘要，`replaces_through` 引用被替代前缀的最后一条 turn，`continuation` 保存产品生成的续跑提示（如有）。如果你只挑 `Answer` 展示给读者，摘要就不会混进回复。它也不同于推理摘要 `Reasoning(SUMMARY)`。

```python
from agentrig import Compaction

for turn in ctx.turns:
    if isinstance(turn, Compaction):
        print(turn.content)
```

继续工作仍使用 `agent.run(ctx, prompt)`，或保存后通过 `AgentContext.load(ctx.id)` 恢复。适配器先计算有效历史，再准备材料，因此被摘要替代的旧附件不必继续存在。编辑历史时要保留压缩边界引用；修改已概括的内容不会自动重算摘要。

OpenCode 支持可准确映射边界的文本摘要、保留尾部与连续压缩；无法重建的原生结构会明确拒绝。Native 暂不支持带压缩记录的上下文，返回 `UNSUPPORTED`。为区分回答、摘要和内部续跑，OpenCode 要等 export 核验出首条有效输出后，`getTurnsIter()` 才开始交付本轮 Prompt 和输出。

## 上下文的四个输入层次

写提示词时最容易犹豫的是：一条规范、一份架构文档、一个临时日志文件，分别应该放在哪里？AgentRig 按生效周期把输入分成四层：

| 层次 | 存放位置 | 生效范围 | 适合放什么 |
| --- | --- | --- | --- |
| 基础指导与能力说明 | `ctx.persist.system`、`tools`、`skills` | 整个会话持续生效 | 角色要求、工具声明、技能索引 `name -> (说明, 正文或路径)` |
| 追加指导与项目背景 | `ctx.persist.instructions` | 整个会话持续生效 | 项目约定、文档路径和阅读提示，按给定顺序排列 |
| 单轮输入 | `Prompt(content, files, skills)` | 只针对当前这一轮 | 本轮任务指令、本轮要看的源码或日志、本轮要启用的技能名 |
| 对话历史 | `ctx.turns` | 随多轮交互不断累积 | 每一轮的 `Prompt`、`Reasoning`、`Answer` 与各类 `ToolCall` |

```python
from pathlib import Path
from agentrig import AgentContext, Prompt

ctx = AgentContext()

# 1. 整个会话有效的约束和技能目录
ctx.persist.system = "回答必须基于源码或日志证据，给出文件路径与行号。"
ctx.persist.skills["triage"] = ("502 故障排查清单", Path("./skills/triage.md"))

# 2. 项目背景说明与文档
ctx.persist.instructions = [
    "先看请求从网关到连接池经过哪几跳。",
    Path("./docs/ARCHITECTURE.md"),
    "本项目禁止引入第三方运行时依赖。",
]

# 3. 发起单轮请求：按需附带临时日志并启用已登记的技能
r1 = agent.run(ctx, ("排查 14:00 的 502 波动", [Path("./logs/1400.log")], ["triage"]))
r2 = agent.run(ctx, Prompt("结合连接池配置给出最小修复方案", files=[Path("./src/pool.py")]))
```

有三个细节值得记一下：

- **相对路径延迟解析**：在 `instructions` 和技能来源中，`"./docs/ARCHITECTURE.md"` 是一句正文，`Path("./docs/ARCHITECTURE.md")` 才指向文件。相对路径到投影时按 `cfg.env.workspace` 解析。`Prompt.files` 则专门放路径。
- **技能引用必须先登记**：`Prompt.skills` 里的名称要在 `ctx.persist.skills` 中存在。指定 `triage` 表达你想用哪个清单；想知道模型是否真的调用了技能工具，要查 `SkillToolCall`。随后读取了哪份参考资料、执行了哪条脚本，各有自己的记录。
- **历史列表可以直接编辑**：`ctx.turns` 就是普通的 Python `list`。你可以直接切片、过滤或删掉过长的旧输出；下一次执行或存盘前会自动重新校验完整性。

---

## 审计本轮新增记录

第二轮只是让 Agent 给出方案。它有没有顺手把连接池也改了？直接查 `r2.turns`，不用先记住第一轮结束时历史有多长：

```python
from agentrig import BashToolCall, EditToolCall, Status, ToolCall, WriteToolCall

for turn in r2.turns:
    if isinstance(turn, EditToolCall):
        print(f"编辑 {turn.path}:{turn.line}")
    elif isinstance(turn, WriteToolCall):
        print(f"写入 {turn.path} (existed={turn.existed})")
    elif isinstance(turn, BashToolCall):
        print(f"执行 {turn.command} -> exit={turn.exit_code}, status={turn.status.value}")
    elif isinstance(turn, ToolCall) and turn.status is not Status.SUCCEEDED:
        print(f"工具未成功 {type(turn).__name__}: {turn.error}")
```

`r2.turns` 的范围到第二轮结束就定了，第三轮再多跑十条命令也不会混进来。不过它和 `ctx.turns` 引用同一批对象。你若改掉某条记录的正文，从两边看到的内容都会变。

如果担心上下文太长，可以先调 `agent.tokenUsage(ctx)` 查询当前产品的实际投影 token 数。如果产品无法给出准确数字，它会返回 `None`，不会拿字符长度拍脑袋估算。

### 如果活儿交给了子代理呢？

假设主代理只回了一句“连接池没有改动”，检查工作由子代理完成。先看父会话里的委派请求与回执，再按会话 ID 找这次取到的独立记录：

```python
from agentrig import SubagentToolCall

for call in r2.turns:
    if isinstance(call, SubagentToolCall):
        print(call.prompt, call.output)
        child = r2.subagent_ctxs.get(call.session_id)
        if child is not None:
            print([t.command for t in child.turns if isinstance(t, BashToolCall)])
```

只有回执也能恢复父会话。子会话取不到，不能据此断言它没跑过命令。需要留存子代理的工作过程时，单独保存 `child`；保存父会话不会递归打包所有子会话。

---

## 独立于 Agent 的持久化与恢复

持久化方法直接定义在 `AgentContext` 上，不需要先构造 `Agent` 或校验模型。写命令行列表页、Web 历史面板或离线分析脚本时可以直接调用：

```python
from pathlib import Path
from agentrig import AgentContext

# 方式一：使用默认目录（EnvConfigBuilder.HOME_CONTEXTS，默认为 ~/.agents/agentrig/contexts）
ctx.save()
all_ids = AgentContext.listContexts()
restored = AgentContext.load(ctx.id)

# 方式二：指定自己的存储目录
custom_dir = Path("./sessions/contexts")
ctx.save(custom_dir)
ids_in_dir = AgentContext.listContexts(custom_dir)
restored_from_dir = AgentContext.load(ctx.id, custom_dir)
```

保存前再想一下例子里的 `1400.log`。如果日志到了午夜就会轮转，明天拿到 `restored` 时，文件名还在，内容却可能换了。要让同事复现下午两点的故障，先把这份日志归档，再把稳定的归档路径交给 `Prompt`。保存上下文只保存引用，不会替你保管文件。

保存与读取有三层保护：

1. **原子落盘与权限控制**：目录权限 `0700`，文件权限 `0600`，先写入同目录临时文件并 `fsync`，再原子替换目标文件，拒绝向符号链接写入。
2. **有序 ID 与版本校验**：新创建的 `id` 带毫秒时间戳前缀，`listContexts()` 按文件名排序就对应创建时间先后。每次 `save()` 都会核对磁盘上现有的 `revision` 并加 1，防止旧副本无声覆盖较新的记录。
3. **公开实例锁与显式分叉**：`AgentContext` 公开了 `ctx.lock`（`threading.Lock`）。`Agent` 执行期间会非阻塞持有这把锁，阻止两个 `Agent` 并发改写同一份 `ctx`；外部多线程读写或落盘同一个实例时也可以共用 `ctx.lock`。需要从同一段历史分叉出独立副本并行运行时，调用 `ctx.fork()` 生成新 `id`、`revision = 0` 和独立 `lock`。

---

## 跨产品接续对话

因为 `AgentContext` 里没有绑死任何一家产品的私有状态，你可以先用 Native 跑一轮，再把同一个 `ctx` 交给 OpenCode 接着做：

```python
with Agent(native_builder) as native_agent:
    r1 = native_agent.run(ctx, "运行 pytest -q 检查测试现状")

with Agent(opencode_builder) as oc_agent:
    r2 = oc_agent.run(ctx, "根据上面的失败输出修复代码")
```

跨产品切换遵循一条硬原则：**要么无损表达，要么明确拒绝**，绝不悄悄丢字段或编造假历史：

- **可双向互通的内容**：`Prompt`、`Answer`、完整推理 `Reasoning(FULL)`，以及常规的 `BashToolCall`（无独立 `workdir`、无非空 `input`、无非空 `stderr`、不依赖特殊 shell 管道的普通命令）可以在 Native 和 OpenCode 之间来回接续。
- **会返回 `UNSUPPORTED` 的情况**：
  - OpenCode 没有独立的 `stdin` 和 `stderr` 字段，因此带有非空 `BashToolCall.input` 或 `stderr` 的记录交给 OpenCode 时会返回 `UNSUPPORTED`。
  - Native 只有 `run_command` 一个工具，因此当历史里出现 `ReadToolCall`、`EditToolCall`、`GrepToolCall` 等其他工具调用或 OpenCode 私有工具记录时，交给 Native 会返回 `UNSUPPORTED`。
- **拒绝后的历史**：若输入投影直接返回 `UNSUPPORTED`，本轮没有输出，收尾后原历史不变。若先交付了有效记录，之后才遇到不支持的结构，则保留本轮 Prompt 和已经核验的输出。需要保留独立起点时可以先 `fork()`。

---

上一篇：[03. 工作区、环境变量与沙箱](03-isolation.md) ｜ 下一篇：[05. 接入新的 Harness 产品](05-extending-harness.md)
