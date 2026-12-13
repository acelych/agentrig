# 三、运行时、执行设施与 CLI 工具

## Agent

`Agent(builder, cli_tools=None)` 持有 `cfg`、`exe` 和配套 Harness。`with` 退出调用 `close()`，不会吞掉用户异常。`run(context, prompt)` 与 `arun(context, prompt)` 均返回 `AgentResult`；前者等待收尾，后者立即返回。首次调用前检查上下文、输入和独占权。禁止重叠运行，`cancel()` 针对当前操作，后续运行重新开始。`close` 失败保留重试能力。

`tokenUsage(context, unit='tokens')` 复用产品投影，无法准确统计时返回 `None`。`copyWorkspace(destination)` 在空闲时导出临时工作区，调用方提供的工作区不作复制。见[运行示例](../02-execution.md)。

## AgentResult

| 字段 | 类型 | 使用方式 |
| --- | --- | --- |
| `status` | `Status` | 明确比较成员，按类别用 `base()` |
| `turns` | `list[TurnContext]` | 本轮主记录引用，`getTurnsIter()` 逐项追踪 |
| `subagent_ctxs` | `dict[str, AgentContext]` | 所有可取得的子上下文，`getTurnsIter(session_id)` 观察指定会话 |
| `clits` | `dict[str, CliToolResult]` | 本轮各工具记录，`getClitsIter(clits_name)` 跟随该工具 `answers` |
| `events` | `list[tuple[Status, str 或 None]]` | `getEventIter()` 跟随通知，主代理标识为 `None` |

三个方法每次返回独立迭代器，读者互不抢占。turn 和提交在结束后读完即退出；事件由调用方显式决定停止。不要对事件迭代器直接调用 `list()`；有限历史直接读 `events`。迭代器本身不控制任务生命周期。未知工具名不能当作空结果。

## Status

见[状态分段与终态约束](../../AGENT.md#31a-统一执行状态)。`UPDATED` 只能出现在通知中。`Status.SUCCEEDED` 的值是 0，不要用真假判断。子会话失败、单条命令失败、业务提交被拒各有独立范围。

## Execution 与 ExecutionResult

`Execution(cfg)` 经 `execute(argv, stdin='', timeout=None, env=None, on_stdout=None, on_stderr=None, cleanup=False)` 同步执行命令。逐管道回调支持实时接收；`env` 只覆盖当前命令。结果是不可变值，字段为 `status`、`returncode`、`stdout`、`stderr`、`error`。自然非零退出保留退出码，启动失败可无退出码。命令成功不证明会话成功。

`cancel`、`cancellationRequested`、`waitForCancellation` 用于中断或协作停止；`resetCancellation` 仅供空闲状态下开始新调用。取消后的有界导出须提供正有限 timeout 及 `cleanup=True`；不会清除取消信号。`close` 回收进程组。详见[隔离说明](../03-isolation.md)。

## CliTool 与 CliToolResult

构造 Agent 时传入 `cli_tools`。子类声明名称和描述，实现 `schema()`，可覆写 `hookQuery()`、`hookReply(data)`。`start(socket_path)` 创建并返回记录；同轮 `fetch(result)`、`stop()` 交付同一对象。取消式停止只发信号。`CliToolResult` 保留 `name`、`status`、`calls`、`answers`、`errors`。服务成功不保证存在有效提交。详见[定义和挂载](../06-clitool.md)。
