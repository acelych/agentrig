# 04. 上下文、持久化与跨产品切换

`AgentContext` 可以脱离 Agent 创建和编辑。把常驻材料放在 `persist` 中，单轮材料放在 `Prompt` 中。

```python
from pathlib import Path
from agentrig import AgentContext, Prompt

ctx = AgentContext()
ctx.persist.system = '你负责审查工程变更。'
ctx.persist.instructions = [Path('AGENTS.md'), '先核对公开接口。']
ctx.persist.skills['audit'] = ('核对设计', '先确认使用目标，再检查调用链。')
prompt = Prompt('审查本轮实现', files=[Path('README.md')], skills=['audit'])
```

在工作区已配置的 `agent` 上调用 `agent.run(ctx, prompt)`。`Path` 按工作区解释，字符串是正文，即使看起来像文件名。技能目录可以包含脚本，引用技能不会自动执行脚本。只从 `SkillToolCall` 判断是否发生了技能工具交互。工作区中输入文件由调用方管理，保存上下文不会打包外部文件。

## 保存、恢复和分叉

```python
ctx.save()
loaded = AgentContext.load(ctx.id)
branch = loaded.fork()
branch.persist.instructions.append('只报告高风险变化。')
```

默认目录是 `EnvConfigBuilder.HOME_CONTEXTS`，也可显式指定目录。保存时检查 `revision` 防止覆盖较新版本。分叉复制记录，分配新身份与锁；并发任务使用独立 Agent 和独立上下文。编辑 turn 列表时保留压缩记录所指向的前序身份。不要从父历史推测子代理内部工作，子上下文需要时单独保存。

## 跨产品使用

`AgentContext` 不绑定原生 session。换产品后仍调用 `agent.run(loaded, prompt)`；若目标无法忠实表达已有历史，结果为 `UNSUPPORTED`。例如 Native 不能重放 OpenCode 的压缩记录。详见[上下文手册](reference/04-context-turns.md)。

旧 `system.meta` 按含义迁入基础 `system` 或追加指导；旧工具说明文本和项目材料放入 `instructions`，技能迁至 `persist.skills`。旧 `task_id` 改名 `session_id`。迁移前先备份旧文件，不能靠字符串形状猜测路径。
