# 06. 自定义 CLI 工具与结构化反馈

> 完整签名与校验规则见手册：[03. 运行时、执行设施与 CLI 工具](reference/03-runtime.md)。
> 本文的结果与起停行为见[CliTool 契约](../AGENT.md#322-clitool-工具通道与结构化反馈契约)。

当你需要让 Agent 交回严格符合格式要求的 JSON（甚至在一轮任务中多次提交结构化结果），靠“在提示词里叮嘱模型输出 JSON，跑完再用正则抠”往往很脆弱：模型多写两句解释、漏掉一个字段或填错一个路径，整轮任务就白跑了。

AgentRig 提供了一套跨 Harness 的 **`CliTool`** 机制：把你的 Python 校验逻辑和业务回调包装成一个标准本地 CLI 工具。无论底层跑的是 `Native` 还是 `OpenCode`，只要允许执行命令，模型就能在运行中途查询格式、提交 JSON、当场收到精准报错并自我修正。

这一章从一个 CI 审查机器人出发。先让应用收到结构化的发现，再加一道规则：**每条发现必须能定位到本次提交的一行原文**。先看一次预期的交互：

```text
Agent → submit_finding   pool.py:3  conn = pool.acquire()
工具  → Agent            第 3 行与引用不符，请重新核对源码。
Agent → submit_finding   pool.py:2  conn = pool.acquire()
工具  → Agent            {"accepted": true, "file": "pool.py"}
应用  ← 接收队列          仅收到第 2 行的记录
```

Agent 负责判断这行代码有没有问题。Python 负责判定文件、行号和引用能否对上。即使定位准确，结论仍可能有误，CI 可以把它作为待复核的评论草稿。

---

## 第一步：继承 `CliTool` 定义工具

最小的 `CliTool` 子类只需声明 `name`、`desc` 并实现 `schema()`。三个钩子按需覆写：

1. **两个抽象静态类属性**：`name`（合法标识符）和 `desc`（工具简介与使用场景）。具体子类漏写会在类定义期直接报错。
2. **`schema(self)`**：返回一份描述预期 JSON 结构的字典。
3. **初始化、查询、提交和轮次钩子**：
   - `hookInit(self, ...)`：每个工具实例只调用一次。形参由下游定义，接收 `builder.clits.add()` 中工具类型之后的位置参数和关键字参数。此时可以直接使用 `self.cfg`，无需覆写 `__init__`。
   - `hookQuery(self)`：当模型无参数调用 `AGENTRIG_TOOL <name>` 时触发；默认返回工具名、`desc` 与剔除 `validator` 后的纯 JSON Schema。
    - `hookReply(self, data)`：只有当模型提交的 JSON 通过全部检查后才会在宿主机子线程里调用；默认返回 `{"accepted": True}` 表示已收到，覆写后的返回值会直接回显给模型。
    - `hookOutRun(self, context, result, next_call) -> Status`：外部周期环绕钩子，默认 `return next_call()`。在所有 CLI 服务启动且取消监视线程就绪后，按工具登记顺序嵌套包裹 `invokeHarness()`（外层先进入、内层先退出）。可在 `try ... finally` 中完成轮前投影、调用 `next_call()` 拿到真实终态 `status`、按需续跑及轮后清理；返回值非 `Status` 时会被归类为 `Status.FAILED`。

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

这段代码把错误分成三类：

- **构造时校验**：`Agent(builder)` 创建工具实例时，基类先设置 `self.cfg` 和服务字段，再调用 `hookInit()`，最后检查 `schema()`。比如把 `required` 拼错成 `require`，构造 Agent 就会抛 `ValueError`。
- **`validator` 只在 Python 侧生效**：模型运行 `AGENTRIG_TOOL submit_finding`（触发默认 `hookQuery()`）查格式时，系统会自动把不可序列化的 `"validator"` 剔除，只给模型看纯净的标准 JSON Schema。
- **`hookReply()` 也可以做业务拒收**：如果 `hookReply(data)` 抛出 `ValueError("原因")`，错误写入 `errors` 并回传给模型，服务仍可接收重交。

路径校验拒绝绝对路径、`..` 和解析后离开工作区的链接，只确认检查时的目标。这个示例不打开文件；若生产回调随后访问文件，还要由调用方约束真实访问及其竞态。

### 让行号和引用对得上

审查开始后，文件可能已经被改过。我们在启动前把这次要审的源码保存在宿主程序的 `snapshot` 中，按文件名取出对应的行。这样校验时不用按模型给出的路径再次打开文件。接着上面的 `FindingTool` 写：

```python
class ReviewFinding(FindingTool):
    def hookInit(self, inbox, *, project, snapshot):
        super().hookInit(inbox, project=project)
        self.lines = {name: text.splitlines() for name, text in snapshot.items()}

    def schema(self):
        schema = super().schema()
        schema["properties"].update({
            "line": {"type": "integer", "minimum": 1},
            "quote": {"type": "string", "minLength": 1},
        })
        schema["required"].extend(["line", "quote"])
        return schema

    def hookReply(self, data):
        lines = self.lines.get(data["file"])
        if lines is None:
            raise ValueError("文件不在本次审查范围内。")
        line = int(data["line"])
        if line > len(lines) or lines[line - 1].strip() != data["quote"].strip():
            raise ValueError(f"第 {line} 行与引用不符，请重新核对源码。")
        return super().hookReply(data)
```

真正把数据放进 `inbox` 的是最后一行调用的父类方法。把入队放在所有检查之后很重要：已经发出去的评论不会因为下一行抛了异常就自动撤回。

---

## 第二步：登记工具类型和业务参数

把上面两个类和下面的代码放进同一个脚本。假设默认配置提供了可调用工具的 Native 兼容模型，Linux 上可用 `bwrap`。也可把 `AgentConfigBuilder.default()` 换成[第 01 章](01-configuration.md#从零开始配置一个-agent)创建的 `builder`。这一步会调用模型。示例只把一份测试源码写入临时工作区；实际接入时，由 CI 从待审提交取出指定文件的内容。

```python
from queue import Queue
from agentrig import Agent, AgentConfigBuilder, AgentContext, Status

snapshot = {"pool.py": "def load(pool):\n    conn = pool.acquire()\n    return conn.read()\n"}
inbox = Queue()
builder = (
    AgentConfigBuilder.default()
    .env.workspace(None)
    .env.mode("sandbox")
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"]})
    .clits.add(ReviewFinding, inbox, project="pool-review", snapshot=snapshot)
)

ctx = AgentContext()
with Agent(builder) as agent:
    pool_file = agent.cfg.env.workspace / "pool.py"
    pool_file.write_text(snapshot["pool.py"], encoding="utf-8")
    task = [
        pool_file,
        "检查 pool.py 中借出连接后没有归还的风险。查询 submit_finding 的格式，"
        "逐条提交发现，引用一行原文。若被拒收，按反馈更正。",
    ]
    result = agent.arun(ctx, task)
    try:
        for item in result.getClitsIter(ReviewFinding.name):
            print(f"待复核：{item['file']}:{item['line']} {item['summary']}")
    finally:
        result.join()

print("会话状态：", result.status.name)
if ReviewFinding.name in result.clits:
    report = ReviewFinding.fetch(result)
    print("服务状态：", report.status.name, "有效提交：", len(report.answers))
    print("拒收与服务错误：", report.errors)
    if result.status is Status.SUCCEEDED and not report.answers:
        print("没有收到发现，仍需确认审查是否覆盖了目标文件。")
else:
    print("提交工具未启动。")
```

这里展示两种消费方式。`inbox` 是应用交给工具的队列，可由常驻服务接收多个 Agent 的发现；`getClitsIter()` 是本轮的观察窗口。示例只从窗口打印进度。**不要两边都发评论**，否则同一条发现会发两次。生产中可以用提交版本、文件、行号和规则编号做去重键。

官方还提供了一个可选的无损历史记忆示例：`from agentrig.clits.examples.memrecall import MemoryRecallTool`。它使用 `hookOutRun` 在同一个 `try ... finally` 内临时投影回忆区、遇到 `Status.FAILED_CONTEXT_OVERFLOW` 时按 `Prompt` 完整回合边界归档弹出并续跑、成功态按溢出阈值归档，并通过 `AGENTRIG_TOOL memrecall` 按中英文词项召回外置 `.jsonl` 历史；详见 [MemoryRecall README](../../agentrig/clits/examples/memrecall/README.md)。

### 不调用模型，先验证拒收路径

只执行前面两个类定义，跳过上面的运行脚本。在空目录中执行以下片段。它直接检查业务回调，模拟已经通过格式校验的两次提交。这里不启动服务，也不验证命令通道。

```python
from queue import Queue
from agentrig import AgentConfigBuilder, ApiFormat, ModelSpec, ProviderSpec

snapshot = {"pool.py": "def load(pool):\n    conn = pool.acquire()\n    return conn.read()\n"}
item = {"file": "pool.py", "line": 3, "quote": "conn = pool.acquire()",
        "severity": "high", "summary": "借出后缺少归还路径"}
inbox = Queue()
spec = ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "https://example.org/v1", "unused")
builder = AgentConfigBuilder().provider.provider(spec)
builder.provider.model(ModelSpec(spec.name, spec.api_format, "demo"))
with builder.build() as cfg:
    tool = ReviewFinding(cfg, inbox, project="pool-review", snapshot=snapshot)
    try:
        tool.hookReply(item)
    except ValueError as error:
        print(error)
    assert inbox.empty()
    tool.hookReply({**item, "line": 2})
    assert inbox.get_nowait()[1]["line"] == 2
```

要看本地替身如何驱动真实的命令客户端、拒收后重交并把回执带到下一轮，见[预订示例](../../tests/clits/test_clitool_e2e.py)。

### 把示例接入自己的应用

- **必须显式放开命令执行权限**：`Native` 需要在 `options` 中打开 `allowedTools: ["run_command"]`，`OpenCode` 需要通过 `permissions` 放行 `bash`（如 `{"permissions": {"bash": "allow"}}`）。有工具声明却未授权时，`builder.validate()`、`builder.build()` 和 `Agent(builder)` 都会在构造工具前直接报错。
- **声明只在内存中传递**：`AgentConfigBuilder(builder)` 保留声明和同一条 `inbox` 队列。`builder.save(path)` 不处理 `clits`，`AgentConfigBuilder.load(path)` 返回的工具表为空。加载后用 `add()` 登记本次需要的工具。
- **运行期技能**：执行和计量时，`Agent` 在独占上下文期间临时登记 `agentrig-cli-tools`，释放占用前移除。请勿用同名技能，冲突时会在受理前报错。
- **追踪提交**：`start(socket_path)` 创建并返回本轮记录。`result.getClitsIter(FindingTool.name)` 可在后台任务运行时逐项读取已接受的 JSON；每个迭代器独立计数。`stop()` 返回同一记录。
- **取出本轮原记录**：`ReviewFinding.fetch(result)` 返回该轮的 `CliToolResult`。工具未成功启动时不在本轮结果中。业务上是否已提交有效答案应看 `answers`，服务可以在零提交时正常收尾。

---

## 第三步：运行期与沙箱下发生了什么

1. **包内固定目录，零代码生成**：`agentrig/clits/` 下固定分发 `clits.py`、`client.py`、`AGENTRIG_TOOL` 薄可执行入口与 `agentrig-cli-tools/SKILL.md`。运行时 `agentrig/clits/` 会被加到 `PATH` 头部，模型在 bash 中直接执行 `AGENTRIG_TOOL <name>`（触发 `hookQuery()`）或 `AGENTRIG_TOOL <name> '<json>'`（或 `--file <path>` / `stdin` 管道，严格拒绝重复键与 `NaN`/`Infinity`，触发 `hookReply(data)`）；在 Native `run_command` 中也可直接以 `argv: ["AGENTRIG_TOOL", "<name>", "<json>"]` 调用。
2. **每个 Agent 独占连接与回收**：`builder.build()` 通过 `CliToolConfig` 为每次构建规划独立的 `socket_dir` 路径和环境变量，不提前创建目录。用同一个 `builder` 构造两个 Agent，会各自创建 `0700` Socket 短目录和独立的 `FindingTool` 实例：它们可以向同一条 `inbox` 队列提交结果，各自的 `AGENTRIG_TOOL_SOCKET_DIR` 指向 `HOME_CACHE/clits/` 下不同的短目录，客户端按 `<工具名>.sock` 连接；`Agent.close()` 在停止工具服务后亲自以 `rmdir` 回收该空目录。
3. **每轮服务与记录**：服务线程直接累积本轮记录；默认 `stop()` 等待在途处理与清理，重复调用返回同一对象。`stop(cancel=True)` 只发布取消请求并立即返回，已进入的回调仍运行到返回。仅清理失败时为 `FAILED_CLEANUP`，重试成功后恢复成功或取消；服务本身失败则保持 `FAILED`。两者都可用 `record.status.base() is Status.FAILED` 判断。下一轮 `start()` 创建新记录，不清空调用方持有的旧结果。
4. **`sandbox` 在构建事务内自动透传**：`AgentConfigBuilder.build()` 在构建事务内将 `CliToolConfig` 规划的只读客户端、入口、Skill、Python 运行依赖和本实例可写的 Socket 子目录合并进生效的 `cfg.env.paths` 与环境变量，`agent.cfg.builder` 仍是调用方原始蓝图。隔离覆盖客户端子进程；`validator` 和钩子在宿主以应用权限运行，调用方负责限定它们的实际访问。

---

上一篇：[05. 接入新的 Harness 产品](05-extending-harness.md) ｜ 返回：[指南首页](README.md) ｜ 查阅完整接口：[参考手册](reference/README.md)
