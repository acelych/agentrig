# 06. 自定义 CLI 工具与结构化反馈

> 完整签名与校验规则见手册：[03. 运行时、执行设施与 CLI 工具](reference/03-runtime.md)。

当你需要让 Agent 交回严格符合格式要求的 JSON（甚至在一轮任务中多次提交结构化结果），靠“在提示词里叮嘱模型输出 JSON，跑完再用正则抠”往往很脆弱：模型多写两句解释、漏掉一个字段或填错一个路径，整轮任务就白跑了。

AgentRig 提供了一套跨 Harness 的 **`CliTool`** 机制：把你的 Python 校验逻辑和业务回调包装成一个标准本地 CLI 工具。无论底层跑的是 `Native` 还是 `OpenCode`，只要允许执行命令，模型就能在运行中途查询格式、提交 JSON、当场收到精准报错并自我修正。

---

## 第一步：继承 `CliTool` 定义工具

一个最小的 `CliTool` 子类只需要写清三样东西，两个回调钩子均带默认实现，按需覆写即可：

1. **两个抽象静态类属性**：`name`（合法标识符）和 `desc`（工具简介与使用场景）。具体子类漏写会在类定义期直接报错。
2. **`schema(self)`**：返回一份描述预期 JSON 结构的字典。
3. **两个可选覆写的钩子**（均可调用 `super()` 扩展）：
   - `hookQuery(self)`：当模型无参数调用 `AGENTRIG_TOOL <name>` 时触发；默认返回工具名、`desc` 与剔除 `validator` 后的纯 JSON Schema。
   - `hookReply(self, data)`：只有当模型提交的 JSON 通过全部检查后才会在宿主机子线程里调用；默认返回 `{"accepted": True}` 表示已收到，覆写后的返回值会直接回显给模型。

### 怎么写 `schema()`？

不用背完整的 JSON Schema 规范，把两类键分清楚就够了：

- **`"properties"` 里面那一层键**：全是你自己定义的业务字段名；
- **其他键**：都是描述规则的关键字（`type`、`properties`、`required`、`additionalProperties`、`items`、`enum`、`const`、`minimum`、`maximum`、`minLength`、`maxLength`、`minItems`、`maxItems`、`description`、`title`），再加上一个可选的自定义关键字 **`"validator"`**（接收当前字段值并返回 `bool` 的回调函数，可写可不写）。

```python
from pathlib import Path
from agentrig import CliTool

class FindingTool(CliTool):
    name = "submit_finding"
    desc = "每定位一个问题就调用本工具提交一条结构化结论，可在一轮内多次提交。"

    def __init__(self, workspace: Path):
        self.workspace = workspace
        super().__init__()

    def schema(self):
        return {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "工作区内存在的相对文件路径",
                    "validator": lambda p: (self.workspace / p).is_file(),
                },
                "severity": {
                    "type": "string",
                    "enum": ["high", "medium", "low"],
                    "description": "问题严重程度",
                },
                "summary": {
                    "type": "string",
                    "minLength": 1,
                    "description": "一句话说明问题",
                },
            },
            "required": ["file", "severity", "summary"],
            "additionalProperties": False,
        }

    def hookReply(self, data):
        # 只有 Schema + validator 全部通过后才会进入这里
        return {"accepted": True, "file": data["file"]}
```

这里有三个贴心细节：

- **写错关键字马上报错**：构造 `FindingTool(repo)` 时就会检查 `schema()`，比如把 `required` 拼错成 `require` 会立刻抛 `ValueError`，不会静默跳过校验。
- **`validator` 只在 Python 侧生效**：模型运行 `AGENTRIG_TOOL submit_finding`（触发默认 `hookQuery()`）查格式时，系统会自动把不可序列化的 `"validator"` 剔除，只给模型看纯净的标准 JSON Schema。
- **`hookReply()` 也可以做业务拒收**：如果 `hookReply(data)` 抛出 `ValueError("原因")`，本次提交会被记为失败并把错误原文回传给模型，让它修正后重交。

---

## 第二步：在 `Agent` 构造时挂载并启用命令权限

`CliTool` 包含运行期 Python 回调，**不能放进静态可序列化的 `AgentConfigBuilder`**，而是在构造 `Agent` 时通过 `cli_tools` 参数传入（支持单个 `CliTool` 或无重名的 `Sequence[CliTool]`）：

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext

repo = Path("/srv/repo")
builder = (
    AgentConfigBuilder.default()
    .env.workspace(repo)
    .env.mode("sandbox")
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"]})
)

with Agent(builder, cli_tools=FindingTool(repo)) as agent:
    result = agent.run(AgentContext(), "审查当前仓库并逐条提交发现的问题")
    report = FindingTool.fetch(result)
    print("提交次数:", report.calls)
    print("有效答案:", report.answers)
    print("失败记录:", report.errors)
```

- **必须显式放开命令执行权限**：`Native` 需要在 `options` 中打开 `allowedTools: ["run_command"]`，`OpenCode` 需要通过 `permissions` 放行 `bash`（如 `{"permissions": {"bash": "allow"}}`）。未放开命令执行时，`Agent(builder, cli_tools=...)` 会直接报错拒绝构造。
- **以 Skill 形式自动注入，不污染你的 `AgentContext`**：每轮运行时，`Agent` 会自动往候选上下文副本的 `SystemContext.skills` 注入 `agentrig-cli-tools` 目录型 Skill（对应 `agentrig/clits/agentrig-cli-tools/SKILL.md`），其 `cue` 直接列出已挂载工具名、`desc` 与快捷用法；调用方自己持有的 `context.persist` 原封不动。
- **强类型取出结果**：用类方法 `FindingTool.fetch(result)` 即可取出本轮的 `CliToolResult(name, calls, answers, errors)`，不需要手写字符串键 `result.cli_tools["submit_finding"]`。

---

## 第三步：运行期与沙箱下发生了什么

1. **包内固定目录，零代码生成**：`agentrig/clits/` 下固定分发 `clits.py`、`client.py`、`AGENTRIG_TOOL` 薄可执行入口与 `agentrig-cli-tools/SKILL.md`。运行时 `agentrig/clits/` 会被加到 `PATH` 头部，模型在 bash 中直接执行 `AGENTRIG_TOOL <name>`（触发 `hookQuery()`）或 `AGENTRIG_TOOL <name> '<json>'`（或 `--file <path>` / `stdin` 管道，严格拒绝重复键与 `NaN`/`Infinity`，触发 `hookReply(data)`）；在 Native `run_command` 中也可直接以 `argv: ["AGENTRIG_TOOL", "<name>", "<json>"]` 调用。
2. **每轮独立 Unix Domain Socket 子线程**：`Agent` 构造时在 `/tmp` 创建 `0700` 短路径独占目录；每次 `run` 开始时对各工具 `start(socket_path)` 启动本轮守护子线程，结束时 `stop()` 回收子线程并返回独立的 `CliToolResult`，跨轮互不串台，空闲期零后台线程。
3. **`sandbox` 自动透传且不污染蓝图**：在 `sandbox` 模式下，`Agent` 会自动把 `agentrig/clits/`（只读，含客户端、入口与 Skill 目录）、`/bin/sh`、Python 只读运行依赖与可写 socket 目录合并进生效隔离白名单；`agent.cfg.builder` 仍保持调用方原始纯净蓝图，不影响后续派生或 `save()`。

---

上一篇：[05. 接入新的 Harness 产品](05-extending-harness.md) ｜ 返回：[指南首页](README.md) ｜ 查阅完整接口：[参考手册](reference/README.md)
