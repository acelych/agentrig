# 04. 上下文、持久化与跨产品切换

> 完整字段与工具类型见手册：[04. 上下文与轮次模型](reference/04-context-turns.md)。

下午两点，网关突然报了一批 502。第一轮，你让 Agent 读日志找线索。第二轮，你想让它对照连接池代码提出修复方案。明天换一位同事接手，哪些东西还能接着用？

两轮用同一个 `AgentContext`，就能接着上次的历史工作。要看第二轮单独做了什么，查这一轮的 `AgentResult`。两份记录都由你持有，关闭 Agent 后仍能读取。

## 上下文的四个输入层次

先把手里的材料分一分。项目规范和架构文档每轮都要用，下午两点的日志只需要在第一轮指定。

| 层次 | 存放位置 | 生效范围 | 适合放什么 |
| --- | --- | --- | --- |
| 基础指导与能力说明 | `ctx.persist.system`、`tools`、`skills` | 整个会话持续生效 | 角色要求、工具声明、技能索引 `name -> (说明, 正文或路径)` |
| 追加指导与项目背景 | `ctx.persist.instructions` | 整个会话持续生效 | 项目约定、文档路径和阅读提示，按给定顺序排列 |
| 单轮输入 | `Prompt(content)` | 在本轮指定，保留后成为历史 | 按顺序排列的文字、文件和技能集合 |
| 对话历史 | `ctx.turns` | 随多轮交互不断累积 | 每一轮的 `Prompt`、`File`、`FileType`、`Reasoning`、`Answer` 与各类 `ToolCall` |

假设你在项目根目录运行下面的脚本，提到的文件都已存在：

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, Prompt, Status

builder = AgentConfigBuilder.default().env.workspace(Path.cwd())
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
with Agent(builder) as agent:
    r1 = agent.run(ctx, [Path("./logs/1400.log"), "排查 14:00 的 502 波动", {"triage"}])
    if r1.status is not Status.SUCCEEDED:
        raise RuntimeError(r1.status.name)
    r2 = agent.run(ctx, Prompt([Path("./src/pool.py"), "结合连接池配置给出最小修复方案"]))
    usage = r2.token_usage
```

有三个细节值得记一下：

- **路径的基准**：`instructions` 和技能来源中的相对路径按工作区解析。`Prompt` 中的 `Path` 在构造时立即按进程当前目录转为绝对路径。若要引用工作区文件，传入 `agent.cfg.env.workspace / "logs/1400.log"`。原文件由应用保管，重放读取当前内容。
- **技能引用必须先登记**：集合里的名称要在 `ctx.persist.skills` 中存在。指定 `triage` 表达你想用哪个清单；想知道模型是否真的调用了技能工具，要查 `SkillToolCall`。随后读取了哪份参考资料、执行了哪条脚本，各有自己的记录。
- **历史列表可以直接编辑**：`ctx.turns` 就是普通的 Python `list`。你可以直接切片、过滤或删掉过长的旧输出；下一次执行或存盘前会自动重新校验完整性。

---

## 审计本轮新增记录

第二轮只是让 Agent 给出方案。它还调用了哪些工具？直接查 `r2.getTurns()`，不用先记住第一轮结束时历史有多长。文件是否真的发生变化，还要在工作区核对差异；即使没有 `EditToolCall`，一条命令也可能改写文件。

```python
from agentrig import BashToolCall, EditToolCall, Status, ToolCall, WriteToolCall

for turn in r2.getTurns():
    if isinstance(turn, EditToolCall):
        print(f"编辑 {turn.path}:{turn.line}")
    elif isinstance(turn, WriteToolCall):
        print(f"写入 {turn.path} (existed={turn.existed})")
    elif isinstance(turn, BashToolCall):
        print(f"执行 {turn.command} -> exit={turn.exit_code}, status={turn.status.value}")
    elif isinstance(turn, ToolCall) and turn.status is not Status.SUCCEEDED:
        print(f"工具未成功 {type(turn).__name__}: {turn.error}")
```

`r2.getTurns()` 每次都返回一个新列表。第三轮再多跑十条命令，也不会混进第二轮的结果。列表里的元素和 `ctx.turns` 中的是同一批对象。你若改掉某条记录的正文，从两边看到的内容都会变。

上面的 `usage` 是该轮执行结束后由 `Harness.__call__` 自动回填的真实 token 总数（取自最近一次模型响应）。产品无法给出准确的 token 数时，`r2.token_usage` 为 `None`；需要占用比例时，调用方可自行结合 `ModelSpec.context_window` 计算。

### 如果活儿交给了子代理呢？

假设主代理只回了一句“连接池没有改动”，检查工作由子代理完成。先看父会话里的委派请求与回执，再按会话 ID 找这次取到的独立记录：

```python
from agentrig import BashToolCall, SubagentToolCall

for call in r2.getTurns():
    if isinstance(call, SubagentToolCall):
        print(call.call_id, call.status.name, call.prompt, call.output)
        child = r2.subagent_ctxs.get(call.session_id)
        if child is not None:
            print([t.command for t in child.turns if isinstance(t, BashToolCall)])
```

为什么用 `call.session_id` 找子会话？主代理可能要求 A 接着查日志，但 OpenCode 找不到 A，另开了 B。这时 `call.requested_session_id` 仍是 A，`call.session_id` 是 B，日志检查的过程要去 B 里找。

只有回执也能恢复父会话。子会话取不到，不能据此断言它没跑过命令。需要留存子代理的工作过程时，单独保存 `child`；保存父会话不会递归打包所有子会话。

### 要把哪几份记录交给下一班？

假设主代理两次请 A 复查，A 又请 B 看日志。主会话里有两次调用 A 的回执，但只有一份 A 的历史，B 的历史也可以直接从同一个字典拿到。按会话保存一次，比遍历每条回执分别保存更合适：

```python
from pathlib import Path
from agentrig import AgentContext, Json

folder = Path("handoff") / ctx.id
folder.mkdir(mode=0o700, parents=True, exist_ok=True)
children = {}
for session_id, child in r2.subagent_ctxs.items():
    child.save(folder / "contexts")
    children[session_id] = child.id
Json.writeFile(folder / "children.json", children)
```

这个例子假设子会话首次存盘。`children.json` 由交接程序管理，键是 OpenCode 的会话编号，值是 `AgentContext.load()` 需要的编号。用 `AgentContext.load(children[session_id], folder / "contexts")` 可以恢复指定子会话。文件记录了对应关系，不保证原生会话还可以续调。主会话和每轮的状态仍需另外保存。

---

## 独立于 Agent 的持久化与恢复

现在 Agent 已经关闭。把刚才的会话保存到默认目录，明天只需凭 ID 就能恢复：

```python
from agentrig import AgentContext

ctx.save()
all_ids = AgentContext.listContexts()
restored = AgentContext.load(ctx.id)
```

如果还想在项目目录里留一份可独立编辑的副本，用 `fork()` 给它新的身份：

```python
from pathlib import Path

branch = restored.fork()
custom_dir = Path("./sessions/contexts")
branch.save(custom_dir)
ids_in_dir = AgentContext.listContexts(custom_dir)
restored_from_dir = AgentContext.load(branch.id, custom_dir)
```

也可以从第一次保存起就指定 `ctx.save(custom_dir)`，以后一直使用该目录。已经保存过的会话带有版本号，直接换到没有对应文件的目录再保存，会触发版本冲突。

保存前再想一下例子里的 `1400.log`。如果日志到了午夜就会轮转，明天拿到 `restored` 时，文件名还在，内容却可能换了。要让同事复现下午两点的故障，先把这份日志归档，再把稳定的归档路径交给 `Prompt`。保存上下文只保存引用，不会替你保管文件。

保存与读取有三层保护：

1. **原子落盘与权限控制**：目录权限 `0700`，文件权限 `0600`，先写入同目录临时文件并 `fsync`，再原子替换目标文件，拒绝向符号链接写入。
2. **ID 与版本校验**：新建会话的 `id` 带毫秒时间戳前缀，`listContexts()` 按文件名排序。同一毫秒内创建的会话不保证先后顺序。再次 `save()` 时会核对磁盘版本，成功后 `revision` 加 1，避免旧副本无声覆盖较新的记录。
3. **公开实例锁与显式分叉**：`AgentContext` 公开了 `ctx.lock`（`threading.Lock`）。`Agent` 执行期间会非阻塞持有这把锁，阻止两个 `Agent` 并发改写同一份 `ctx`；外部多线程读写或落盘同一个实例时也可以共用 `ctx.lock`。需要从同一段历史分叉出独立副本并行运行时，调用 `ctx.fork()` 生成新 `id`、`revision = 0` 和独立 `lock`。

---

## 压缩历史与继续工作

排查持续了几十轮，OpenCode 自动压缩了前半段对话。为什么打开 `ctx.turns`，两点那份日志的引用还在？因为**保留下来的历史**和**下一轮发给模型的内容**是两件事。

```python
from agentrig import Compaction

for turn in ctx.turns:
    if isinstance(turn, Compaction):
        print("摘要覆盖至：", turn.replaces_through)
        print(turn.content)
```

`Compaction` 是一条新记录。`replaces_through` 指向被摘要替代的最后一条旧记录，`continuation` 保存产品实际生成的续跑提示（如有）。它和普通回答 `Answer`、推理摘要 `Reasoning(SUMMARY)` 各有用途。

继续用 `agent.run(ctx, prompt)` 时，OpenCode 先确定有效历史，再读取所需材料。若日志只被已替代的旧记录引用，重放不再依赖该文件。编辑旧历史不会自动重算摘要，删除记录时还要保留有效的压缩边界。无法准确重建的结构会明确拒绝。Native 暂不支持带压缩记录的历史。

---

## 跨产品接续对话

下面另开一段会话。假设 `native_builder` 和 `opencode_builder` 指向同一个项目，并且已授予所需的命令权限。先用 Native 跑测试，再让 OpenCode 在会话分支上接着排查：

```python
from agentrig import Agent, AgentContext, Status

ctx = AgentContext()
with Agent(native_builder) as native_agent:
    r1 = native_agent.run(ctx, "运行 pytest -q 检查测试现状")
    if r1.status is not Status.SUCCEEDED:
        raise RuntimeError(r1.status.name)

trial = ctx.fork()
with Agent(opencode_builder) as oc_agent:
    r2 = oc_agent.run(trial, "根据上面的失败输出修复代码")
if r2.status is Status.UNSUPPORTED:
    print("无法重放这份历史，保留原会话，检查不兼容的记录。")
elif r2.status is Status.SUCCEEDED:
    ctx = trial
else:
    print("接续未完成：", r2.status.name)
```

跨产品切换遵循一条硬原则：**要么无损表达，要么明确拒绝**，绝不悄悄丢字段或编造假历史：

- **可双向互通的内容**：`Prompt`、`Answer`、完整推理 `Reasoning(FULL)`，以及常规的 `BashToolCall`（无独立 `workdir`、无非空 `input`、无非空 `stderr`、不依赖特殊 shell 管道的普通命令）可以在 Native 和 OpenCode 之间来回接续。
- **会返回 `UNSUPPORTED` 的情况**：
  - OpenCode 没有独立的 `stdin` 和 `stderr` 字段，因此带有非空 `BashToolCall.input` 或 `stderr` 的记录交给 OpenCode 时会返回 `UNSUPPORTED`。
  - Native 只有 `run_command` 一个工具，因此当历史里出现 `ReadToolCall`、`EditToolCall`、`GrepToolCall` 等其他工具调用或 OpenCode 私有工具记录时，交给 Native 会返回 `UNSUPPORTED`。
- **拒绝后的历史**：若输入投影直接返回 `UNSUPPORTED`，本轮没有输出，收尾后原历史不变。若先交付了有效记录，之后才遇到不支持的结构，则保留本轮 Prompt 和已经核验的输出。需要保留独立起点时可以先 `fork()`。

---

**交接前自查**：同事能用编号加载主会话吗？历史引用的文件还在吗？需要的子会话是否另存了？两人共用同一个工作区时，`fork()` 只隔离对话，不会隔离文件改动。

上一篇：[03. 工作区、环境变量与沙箱](03-isolation.md) ｜ 接入自己的助手：[05. 扩展 Harness](05-extending-harness.md) ｜ 给现有助手增加工具：[06. CLI 工具](06-clitool.md)
