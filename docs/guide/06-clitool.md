# 06. 自定义 CLI 工具与结构化反馈

> 完整签名与校验规则见手册：[03. 运行时、执行设施与 CLI 工具](reference/03-runtime.md)。
> 本文的结果与起停行为见[CliTool 契约](../AGENT.md#322-clitool-工具通道与结构化反馈契约)。

当你需要让 Agent 交回严格符合格式要求的 JSON（甚至在一轮任务中多次提交结构化结果），靠“在提示词里叮嘱模型输出 JSON，跑完再用正则抠”往往很脆弱：模型多写两句解释、漏掉一个字段或填错一个路径，整轮任务就白跑了。

AgentRig 提供了一套跨 Harness 的 **`CliTool`** 机制：把你的 Python 校验逻辑和业务回调包装成一个标准本地 CLI 工具。无论底层跑的是 `Native` 还是 `OpenCode`，只要允许执行命令，模型就能在运行中途查询格式、提交 JSON、当场收到精准报错并自我修正。

---

## 第一步：继承 `CliTool` 定义工具

最小的 `CliTool` 子类只需声明 `name`、`desc` 并实现 `schema()`。三个钩子按需覆写：

1. **两个抽象静态类属性**：`name`（合法标识符）和 `desc`（工具简介与使用场景）。具体子类漏写会在类定义期直接报错。
2. **`schema(self)`**：返回一份描述预期 JSON 结构的字典。
3. **初始化、查询和提交钩子**：
   - `hookInit(self, ...)`：每个工具实例只调用一次。形参由下游定义，接收 `builder.clits.add()` 中工具类型之后的位置参数和关键字参数。此时可以直接使用 `self.cfg`，无需覆写 `__init__`。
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

    def hookInit(self, inbox, *, project):
        self.inbox = inbox
        self.project = project

    def validateFile(self, value: str) -> bool:
        relative = Path(value)
        if relative.is_absolute() or ".." in relative.parts:
            return False
        try:
            workspace = self.cfg.env.workspace.resolve(strict=True)
            target = (workspace / relative).resolve(strict=True)
            return target.is_relative_to(workspace) and target.is_file()
        except (OSError, RuntimeError, ValueError):
            return False

    def schema(self):
        return {
            "type": "object",
            "properties": {
                "file": {
                    "type": "string",
                    "description": "工作区内存在的相对文件路径",
                    "validator": self.validateFile,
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
        self.inbox.put((self.project, data))
        return {"accepted": True, "file": data["file"]}
```

这里有三个贴心细节：

- **构造时校验**：`Agent(builder)` 创建工具实例时，基类先设置 `self.cfg` 和服务字段，再调用 `hookInit()`，最后检查 `schema()`。比如把 `required` 拼错成 `require`，构造 Agent 就会抛 `ValueError`。
- **`validator` 只在 Python 侧生效**：模型运行 `AGENTRIG_TOOL submit_finding`（触发默认 `hookQuery()`）查格式时，系统会自动把不可序列化的 `"validator"` 剔除，只给模型看纯净的标准 JSON Schema。
- **`hookReply()` 也可以做业务拒收**：如果 `hookReply(data)` 抛出 `ValueError("原因")`，错误写入 `errors` 并回传给模型，服务仍可接收重交。

路径校验拒绝绝对路径、`..` 和解析后离开工作区的链接，只确认检查时的目标。这个示例不打开文件；若生产回调随后访问文件，还要由调用方约束真实访问及其竞态。

---

## 第二步：登记工具类型和业务参数

把工具类传给 `builder.clits.add()`。下面的 `inbox` 和 `project` 会原样传给 `FindingTool.hookInit`。实际工作区由 Agent 的配置提供，即使选择自动创建的临时工作区，工具也能取得正确路径。

```python
from pathlib import Path
from queue import Queue
from agentrig import Agent, AgentConfigBuilder, AgentContext

repo = Path("/srv/repo")
inbox = Queue()
builder = (
    AgentConfigBuilder.default()
    .env.workspace(repo)
    .env.mode("sandbox")
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"]})
    .clits.add(FindingTool, inbox, project="AgentRig")
)

with Agent(builder) as agent:
    result = agent.run(AgentContext(), "审查当前仓库并逐条提交发现的问题")
    print("会话状态:", result.status.value)
    if FindingTool.name in result.clits:
        report = FindingTool.fetch(result)
        print("服务状态:", report.status.value)
        print("提交次数:", report.calls)
        print("有效答案:", report.answers)
        print("失败记录:", report.errors)
```

- **必须显式放开命令执行权限**：`Native` 需要在 `options` 中打开 `allowedTools: ["run_command"]`，`OpenCode` 需要通过 `permissions` 放行 `bash`（如 `{"permissions": {"bash": "allow"}}`）。有工具声明却未授权时，`Agent(builder)` 会在构造工具前报错。
- **声明只在内存中传递**：`AgentConfigBuilder(builder)` 保留声明和同一条 `inbox` 队列。`builder.save(path)` 不处理 `clits`，`AgentConfigBuilder.load(path)` 返回的工具表为空。加载后用 `add()` 登记本次需要的工具。
- **运行期技能**：执行和计量时，`Agent` 在独占上下文期间临时登记 `agentrig-cli-tools`，释放占用前移除。请勿用同名技能，冲突时会在受理前报错。
- **追踪提交**：`start(socket_path)` 创建并返回本轮记录。`result.getClitsIter(FindingTool.name)` 可在后台任务运行时逐项读取已接受的 JSON；每个迭代器独立计数。`stop()` 返回同一记录。
- **取出本轮原记录**：`FindingTool.fetch(result)` 返回该轮的 `CliToolResult`。工具未成功启动时不在本轮结果中。业务上是否已提交有效答案应看 `answers`，服务可以在零提交时正常收尾。

---

## 第三步：运行期与沙箱下发生了什么

1. **包内固定目录，零代码生成**：`agentrig/clits/` 下固定分发 `clits.py`、`client.py`、`AGENTRIG_TOOL` 薄可执行入口与 `agentrig-cli-tools/SKILL.md`。运行时 `agentrig/clits/` 会被加到 `PATH` 头部，模型在 bash 中直接执行 `AGENTRIG_TOOL <name>`（触发 `hookQuery()`）或 `AGENTRIG_TOOL <name> '<json>'`（或 `--file <path>` / `stdin` 管道，严格拒绝重复键与 `NaN`/`Infinity`，触发 `hookReply(data)`）；在 Native `run_command` 中也可直接以 `argv: ["AGENTRIG_TOOL", "<name>", "<json>"]` 调用。
2. **每个 Agent 独占连接**：用同一个 `builder` 构造两个 Agent，会得到两个 `FindingTool` 实例。它们可以向同一条 `inbox` 队列提交结果，各自的 `AGENTRIG_TOOL_SOCKET_DIR` 则指向 `HOME_CACHE/clits/` 下不同的短目录，客户端按 `<工具名>.sock` 连接。
3. **每轮服务与记录**：服务线程直接累积本轮记录；默认 `stop()` 等待在途处理与清理，重复调用返回同一对象。`stop(cancel=True)` 只发布取消请求并立即返回，已进入的回调仍运行到返回。仅清理失败时为 `FAILED_CLEANUP`，重试成功后恢复成功或取消；服务本身失败则保持 `FAILED`。两者都可用 `record.status.base() is Status.FAILED` 判断。下一轮 `start()` 创建新记录，不清空调用方持有的旧结果。
4. **`sandbox` 自动透传**：Agent 将客户端、入口、Skill、Python 运行依赖和本实例的 Socket 子目录合并进生效白名单，`agent.cfg.builder` 仍是调用方原始蓝图。隔离覆盖客户端子进程；`validator` 和钩子在宿主以应用权限运行，调用方负责限定它们的实际访问。

---

上一篇：[05. 接入新的 Harness 产品](05-extending-harness.md) ｜ 返回：[指南首页](README.md) ｜ 查阅完整接口：[参考手册](reference/README.md)
