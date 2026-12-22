# MemoryRecall (`memrecall`)

`memrecall` 是 AgentRig 官方提供的可选 `CliTool` 示例，为 Agent 提供**无损归档 + 按需召回**的双队列记忆能力（“回忆”）。

它把长会话拆成两个先进先出（FIFO）区域，配合一个本地 `.jsonl` 外置会话历史文件：

- **工作区（Working FIFO）**：保留当前 `AgentContext.turns` 中最近的完整对话回合；当上下文占用达到溢出阈值时，最老的完整回合**无损归档**到 `.jsonl` 文件，不做有损摘要。
- **回忆区（Recall FIFO）**：保存模型通过命令行工具主动从 `.jsonl` 历史中检索召回的记忆片段，在每轮开始前以只读参考块投影给模型，超出容量时按 FIFO 挤出最老的回忆。

---

## 快速接入

用户只需传入一个路径（已有 `.jsonl` 文件或目录），其余的检索、回忆区维护、token 监控与溢出归档全部由 `memrecall` 在轮次钩子中自动完成：

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext
from agentrig.clits.examples.memrecall import MemoryRecallTool

builder = (
    AgentConfigBuilder.default()
    .env.workspace(Path("."))
    .clits.add(MemoryRecallTool, Path("./memories"))
)

ctx = AgentContext()
with Agent(builder) as agent:
    result = agent.run(ctx, "继续排查上次的构建失败原因")
```

### 路径参数约定

- **传入目录（如 `Path("./memories")`）**：若目录不存在则自动创建，并在该目录下新建一个独立的 `.jsonl` 外置会话历史文件（如 `memory-<timestamp>-<id>.jsonl`）。
- **传入文件路径（如 `Path("./memories/project.jsonl")`）**：直接使用该 `.jsonl` 文件作为外置会话历史（不存在时在首次归档时创建；已存在时直接用于检索并继续追加归档）。

---

## 可选构造参数

```python
builder.clits.add(
    MemoryRecallTool,
    path,                          # Path | str：.jsonl 文件路径或存放目录
    overflow_ratio=0.75,           # float：result.token_usage / model.context_window 触发归档的阈值
    keep_recent_rounds=4,          # int：溢出归档时工作区至少保留的最近完整回合数
    max_working_rounds=None,       # int | None：当无法获知 token_usage 或 context_window 时的兜底回合上限
    recall_capacity=6,             # int：回忆区 FIFO 最多保留的召回条目数
    default_top_k=3,               # int：模型未指定 top_k 时的默认返回条数
)
```

| 参数 | 默认值 | 说明 |
| :--- | :--- | :--- |
| `path` | 必填 | 外置历史 `.jsonl` 文件路径，或用于新建 `.jsonl` 的目录路径。 |
| `overflow_ratio` | `0.75` | 当 `result.token_usage` 与 `ModelSpec.context_window` 均可用，且 `token_usage / context_window >= overflow_ratio` 时触发工作区溢出归档。 |
| `keep_recent_rounds` | `4` | 每次溢出归档后，工作区至少保留的最近完整回合数（按 `Prompt` 边界整轮切分，绝不腰斩工具调用链）。 |
| `max_working_rounds` | `None` | 兜底策略：若网关未返回 `token_usage` 或模型无 `context_window`，且设置了此值，则当工作区完整回合数超过该值时触发归档；为 `None` 时不做盲目裁剪（Fail-Closed）。 |
| `recall_capacity` | `6` | 回忆区 FIFO 容量上限，超过时淘汰最老的召回条目；同一条历史记录再次被召回时刷新到队尾，不重复占位。 |
| `default_top_k` | `3` | 模型调用检索工具未传 `top_k` 时默认返回的命中条数。 |

---

## 模型侧命令行交互

注册后，模型通过标准 `AGENTRIG_TOOL` 即可自主查询和召回历史记忆：

```bash
# 查看工具说明与 JSON Schema
AGENTRIG_TOOL memrecall

# 检索历史记忆
AGENTRIG_TOOL memrecall '{"query": "bwrap sandbox permission error", "top_k": 3}'
```

### 输入 Schema

| 字段 | 类型 | 必填 | 说明 |
| :--- | :--- | :--- | :--- |
| `query` | `string` | 是 | 检索词或问题描述（非空字符串）。 |
| `top_k` | `integer` | 否 | 返回条数上限（`>= 1`，默认 `default_top_k`）。 |

### 输出行为

- 工具以纯 Python 标准库对 `.jsonl` 历史记录执行全文／词项相关性打分（BM25 / 词项匹配，支持中英文），**当轮立刻通过 stdout 返回命中的记忆片段**，模型无需等待下一轮即可使用。
- 同时将本次命中的片段推入**回忆区 FIFO**，使其在后续轮次中持续可见，直到被更新的回忆挤出。

---

## 单轮生命周期

`memrecall` 依赖 `CliTool` 的外部环绕钩子 `hookOutRun(context, result, next_call)`，在单个 `try ... finally` 内协调轮前注入、溢出接管续跑、成功态归档与指令撤回，不与运行中的 `Harness` 竞争 `AgentContext`：

1. **调用前（进入 `hookOutRun`）**：
   - 将当前回忆区 FIFO 中的条目渲染为只读参考指令块（标明来源序号与归档时间），用局部变量保存并临时追加到 `context.persist.instructions`。
   - 不直接往 `context.turns` 插入历史 `TurnContext`，因此对 **Native / OpenCode / Codex** 三家 Harness 100% 兼容，不会触发对话结构校验失败或跨产品不兼容。
2. **调用中（`next_call()` / `hookReply(data)`）**：
   - 释放内部锁后调用 `next_call()` 运行 `Harness`；模型通过 `AGENTRIG_TOOL memrecall` 检索时，`hookReply` 读取 `.jsonl` 归档文件返回命中片段，并更新回忆区 FIFO。
3. **溢出接管与续跑**：
   - 若 `next_call()` 返回 `Status.FAILED_CONTEXT_OVERFLOW`，则按 `Prompt` 边界尝试弹出最老回合（至少保留当前轮、遵守 `Compaction.replaces_through` 引用防线）并无损归档到 `.jsonl`；
   - 若溢出发生在开头（末尾仍是原始 `Prompt`），直接带原 `Prompt` 续跑；若发生在单轮中途（末尾非 `Prompt`），追加 `Prompt("System: Continue with previous context.")` 后再调用 `next_call()`；
   - 若无法继续弹出则停止续跑并诚实返回 `Status.FAILED_CONTEXT_OVERFLOW`。
4. **收尾（成功态归档与 `finally`）**：
   - 仅当最终 `status is Status.SUCCEEDED` 时，根据 `result.token_usage` 与 `ModelSpec.context_window`（或 `max_working_rounds` 兜底）执行常规归档；
   - 在 `finally` 中按局部变量引用精准移除轮前注入的临时回忆指令，保持调用方 `context.persist` 干净。

---

## 外置历史 `.jsonl` 格式

每行一条完整归档回合（UTF-8 JSON），保留原始 `TurnContext.toJson()` 结构，便于无损还原与离线检索：

```json
{"seq": 1, "archived_at": "2026-12-22T01:30:00Z", "context_id": "ctx-...", "turns": [{"type": "prompt", "...": "..."}, {"type": "answer", "...": "..."}], "text": "...可检索纯文本摘要..."}
```

- **单行自包含**：追加写入不重写历史行，兼容增量读取与外部工具分析。
- **只追加不覆盖**：已有 `.jsonl` 文件中的历史记录永久保留，可跨多个 `AgentContext` 复用。

---

## 边界与非目标

- **零第三方依赖**：检索与归档全部使用 Python 标准库，不引入向量数据库或外部 Embedding 服务（后续可通过子类覆盖检索器扩展外部向量检索）。
- **不改写运行中历史**：所有对 `ctx.turns` 的出队归档仅发生在 `next_call()` 返回后的 `hookOutRun`（溢出接管续跑或成功态常规归档），避免破坏正在运行的外部进程状态或 KV Cache。
- **可选组件**：不注册 `MemoryRecallTool` 时，对 AgentRig 核心零开销、零侵入。
