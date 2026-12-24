# MemoryRecall

MemoryRecall 是可选的 AgentRig CLI 工具。它把完整的旧交互归档至本地 SQLite，让模型查阅历史、选择要带到后续调用的回忆，也可在下游明确授权后归纳和删除记忆。[架构设计](ARCH.md)说明对象归属、状态转换和失败边界。

## 接入

需要 Python 的 sqlite3 支持 FTS5、本机可写数据库目录和允许执行命令的 Harness。产品自动压缩必须关闭。工具会补齐未设置的选项，明确冲突的配置会在构建时被拒绝。

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext
from agentrig.clits.examples import MemoryRecallTool

builder = AgentConfigBuilder.default()
builder.clits.add(MemoryRecallTool, Path("history.sqlite"), allow_governance=False)
ctx = AgentContext()
with Agent(builder) as agent:
    result = agent.run(ctx, "查阅上次构建失败的原因，给出复查步骤。")
    print(result.status.name)
    tool = agent.clits["memrecall"]
    print(tool.listRecalled())
    tool.clearRecall()
```

要复用长期历史，请传入同一个数据库文件。传入目录时每个实例建立独立文件，可通过 tool.path 取得实际路径。共享库的多个 Agent 能查看同一批活跃记录，各自保留独立的内存回忆区。新 Agent 的回忆区从空开始。同一 Agent 换任务时，下游应在上一轮完成后决定保留、清空或按身份重新加载。访问隔离要求不同的任务应使用不同数据库。

| 参数 | 默认值 | 行为 |
| --- | --- | --- |
| path | 必填 | 指定数据库文件或存放独立数据库的目录 |
| working_ratio | 0.30 | 工作区预算占模型窗口的比例 |
| recall_ratio | 0.30 | 当前回忆区预算占模型窗口的比例 |
| keep_recent_rounds | 1 | 正常归档时至少保留的最新回合数 |
| default_top_k | 3 | 默认搜索条数 |
| allow_governance | False | 开启后允许模型归纳和删除共享档案中的记录 |

两项比例均为正，合计至多为 1。窗口取 ModelSpec.context_window，缺省按 1,000,000 tokens 估计。真实用量可用时参与工作区预算校准。队列成本属于估算值。

## 只读盘点与显式召回

在启用工具的模型执行环境中，运行 `AGENTRIG_TOOL memrecall` 查看当前允许的操作。提交示例：

```sh
AGENTRIG_TOOL memrecall '{"action":"browse","limit":10}'
AGENTRIG_TOOL memrecall '{"action":"search","query":"构建失败","load":false}'
AGENTRIG_TOOL memrecall '{"action":"get","seq":12}'
AGENTRIG_TOOL memrecall '{"action":"recall","seqs":[12,35]}'
AGENTRIG_TOOL memrecall '{"action":"recalled"}'
AGENTRIG_TOOL memrecall '{"action":"evict","seqs":[12]}'
AGENTRIG_TOOL memrecall '{"action":"clear"}'
```

显式 search、browse 和 get 默认只读。browse 用 since、until 指定带时区的 ISO 时间范围（含起点，不含终点），用 order 选择 asc 或 desc，默认每页 20 条，最多 100 条。将 next_cursor 作为下一页的 cursor，并沿用原筛选条件。get 默认返回 text，选择 field=turns 可分段获取原始交互 JSON 字符串。offset 和 length 按字符计算，按 next_offset 拼接到 complete 为真后再解析。结果仍作为本次工具回执被模型看到，后续轮次不会因此自动注入。设置 load=true 时加载活跃记忆。旧请求 `{"query":"构建失败","top_k":2}` 仍检索并加载。

重复召回刷新到队尾，超出预算从队首淘汰。clear 和 evict 只改变当前工具实例的回忆区。每次执行前核对可用记录，临时指导在本次调用结束后移除。已送给模型的内容和以往工具回执不会被追溯改写。

## 治理共享档案

**授权范围是整个档案。** 只有下游明确配置 `allow_governance=True` 后才能提交 merge 和 delete。开启后，模型可以删除同一库内其他 Agent 的记录，不需要逐条人工确认。revision 只防止过期写入。若不同任务不应相互治理，请使用不同的数据库。处理不可信材料的普通任务应保留默认设置。先读取记录的当前 seq 和 revision。以下身份仅作示意，版本冲突时重新读取，不能盲目重试。

```sh
AGENTRIG_TOOL memrecall '{"action":"merge","sources":[{"seq":12,"revision":1},{"seq":35,"revision":1}],"text":"两次构建都因缺少系统头文件而失败。"}'
AGENTRIG_TOOL memrecall '{"action":"sources","seq":36}'
AGENTRIG_TOOL memrecall '{"action":"delete","seq":12,"revision":2}'
```

归纳需要至少两条不同的活跃来源，可以继续归纳已有归纳。原记录转为 SUPERSEDED，退出检索和回忆区，仍可按身份追溯。模型负责归纳的准确性。归档保存交互中实际出现的内容，附件保留原路径引用。工具不提供脱离已有交互的自由写入。

删除清除该记录的可读材料，保留必要的身份及关系。删除来源不会自动删除已有归纳，删除归纳也不恢复原始来源。数据库提交后即使模型执行失败也不会自动撤销。授权控制的是工具操作，下游仍须妥善限制对数据库、备份和原文件的直接访问。

## 运行和迁移

正常成功后按预算归档。发生 FAILED_CONTEXT_OVERFLOW 时，工具尝试移出安全的旧前缀并通过现有环绕链继续执行。切点不能使保留历史中的 Compaction 引用失效。持久化成功后才移除旧回合。没有安全空间时保留溢出状态。

从旧版迁移前停止写入 JSONL，选择不存在的新数据库文件。迁移保留原编号和完整 turns，不删除源文件。迁移失败请根据行号修正输入后重新导入。正常运行只写 SQLite。

```python
from pathlib import Path
from agentrig.clits.examples import MemoryRecallTool

MemoryRecallTool.migrate(Path("history.jsonl"), Path("history.sqlite"))
```
