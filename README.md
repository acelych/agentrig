<h1 align="center">AgentRig</h1>

<p align="center"><strong>用程序组织工作，用 Agent 解决问题。</strong></p>

<p align="center">AgentRig 允许你在脚本、后台服务或桌面应用里调用 Agent，给它准备工作环境，在它工作时交换格式化数据，再根据实际结果决定下一步。</p>

<p align="center">
  <a href="#快速开始"><img src="https://img.shields.io/badge/快速开始-0969DA?style=flat-square" alt="快速开始"></a>
  <a href="docs/guide/README.md"><img src="https://img.shields.io/badge/使用指南-007C83?style=flat-square" alt="使用指南"></a>
  <a href="docs/guide/reference/README.md"><img src="https://img.shields.io/badge/API_参考-8250DF?style=flat-square" alt="API 参考"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-2DA44E?style=flat-square" alt="MIT License"></a>
</p>

## 设计动机

用惯了 Claude Code、Codex 或 OpenCode，你大概有过这样的念头：“它连这个都能做？那我以前写的那个脚本，终于可以写完了。”

比如，几年前你给自己写了个小程序，每天早上把关注的开源项目、技术社区和论文网站扫一遍，去重、排序，发到邮箱里。起初你每天都看。后来订阅越来越多，邮件越来越长，你又给邮箱加了条规则，自动把它们归到“稍后阅读”。

你真正想知道的是：“上个月我折腾了两天也没解决的那个问题，最近有人想出办法了吗？”

试着把当时的笔记和今天的邮件一起交给 Agent，它居然从一篇标题毫不相干的文章里找到了线索。你点进去看了看，还真值得一读。

很好。明天早上也来这么一次呢？

类似的念头可能还冒出来过好几次。既然它能从日志里找出故障线索，能不能在值班电话响起之前，就把调查结果附在告警里？既然它能对照源码看出一篇文档哪里写错了，能不能在软件发布新版本之前，把几百篇文档都检查一遍？

你把做法写成 Skill，把脚本接成工具。处理一篇，效果很好。处理几百篇，你开始惦记另一串问题：昨天跑到哪儿了？漏了哪几篇？哪些真的检查过，哪些只生成了初稿？刚才服务断了一会儿，重来会不会把已经审过的也覆盖掉？

于是你开了几个窗口，分批派活，等结果，查进度，把没通过检查的退回去。忙了一圈才发现，**你明明是个程序员，却在亲自充当程序的控制流。**

更有意思的是，定时、去重、记录进度、失败后接着跑，这些代码你很可能早就写过了。当初那个脚本，明明只差一步。

### 调用关系

把脚本接成工具之后，有个问题值得想一想：**究竟是谁在调用谁？**

平时打开一个编程助手，大致是这样工作的：

![开发者提出要求，Agent 选用技能、调用工具、委派任务，再交付结果](docs/assets/agent-led.svg)

你提出目标，Agent 决定先看什么、调用哪些工具、遇到问题怎么调整。开发一个新功能时，你们可能聊到一半，才发现原来的需求就值得重新想想。这种时候，随时可以插话、改主意，正是交互式助手好用的地方。

再看每天早上发邮件的订阅程序。它已经会调用采集器获取文章，调用邮件服务发信。现在多了一个可以调用的模块：Agent。

![定时器触发订阅程序，程序调用采集器、Agent、校验器和邮件服务](docs/assets/app-led.svg)

程序把文章和笔记交给 Agent，拿回推荐，再把引文交给校验器核对。哪天你只想收到原来的订阅列表，跳过推荐这一步，邮件照发。

### 任务划分与验证

调用关系倒过来以后，你还可以改变模型面对的问题。

> 从今天的更新里挑出与这份笔记有关的文章。每篇给出原文编号，摘录一段关键原话，解释它对笔记里的哪个问题有帮助。没有合适的就留空。

模型通常更擅长解决目标明确、能得到具体反馈的问题。比如它找对了文章，却把自己的概括当成了引文。程序可以直接在原文里查找，把“第 42 篇里找不到这句话，请重新摘录”送回同一次对话。至于一篇讲数据库的文章为什么可能帮你解决文件系统的问题，尽可以让它去探索。

程序能核实引文，文章值不值得读，最后还得看你。等你发现某类推荐特别有用，便可以把这条经验写进明天的筛选流程。

AgentRig 负责运行 Agent、管理工作环境和交付执行记录。任务怎么拆、用什么验证、哪里需要人来判断，都由你的应用决定。

## 基本用法

### 调用 Agent

给早上那封邮件加一栏“值得读”。假设订阅程序已经把今天的更新整理成一段文本 `updates`，你的研究笔记放在 `notes` 里。发信前，先让 Agent 挑一篇：

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Status

builder = AgentConfigBuilder.default()
ctx = AgentContext()
prompt = f"根据我的笔记推荐一篇文章，说明理由。\n笔记：{notes}\n今日更新：{updates}"

with Agent(builder) as agent:
    result = agent.run(ctx, prompt)

if result.status is Status.SUCCEEDED:
    for turn in result.getTurns():
        if isinstance(turn, Answer):
            print(turn.content)
```

把 `print()` 换成往邮件里追加正文的代码，这一栏就有了。哪天调用失败，订阅程序照常发送原来的邮件。

### 会话分支与并行执行

读完推荐，你想追问两件事。刚才的 `Agent` 已经关闭，但笔记、今日更新和推荐理由都还在 `ctx` 里。用 `ctx.fork()` 分出两份对话，就可以同时问：

```python
with Agent(builder) as a, Agent(builder) as b:
    first = a.arun(ctx.fork(), "这篇文章里哪段话最值得细读？请摘录原文。")
    second = b.arun(ctx.fork(), "对照我的笔记，文章里的办法有哪些地方不适用？")
    first.join()
    second.join()
```

`arun()` 启动后台线程，立即返回本轮结果，无需 `await`。`join()` 后，程序可以分别检查两轮的 `status`，从 `getTurns()` 取回回答。两边的回答都不会写进原来的 `ctx`。

`ctx.fork()` 只分出对话。这里两个 Agent 共用同一份只读材料；如果需要各自修改文件，就给它们分别配置工作区。

[观察进度与取消任务](docs/guide/02-execution.md) · [保存、分支和复用会话](docs/guide/04-context.md) · [隔离工作区](docs/guide/03-isolation.md)

### 自定义工具与双向交互

如果每天要推荐好几篇文章，你可以让 Agent 每找到一条线索就提交一次，当场知道引文对不对。

用 `CliTool` 把你的订阅程序接进来。`articles` 按编号保存当天的原文，`inbox` 是待选推荐的队列：

```python
from agentrig import CliTool

class Recommend(CliTool):
    name = "recommend"
    desc = "提交文章编号、原文摘录和推荐理由。"

    def hookInit(self, articles, inbox):
        self.articles, self.inbox = articles, inbox

    def schema(self):
        text = {"type": "string", "minLength": 1}
        return {
            "type": "object",
            "properties": {"id": text, "quote": text, "reason": text},
            "required": ["id", "quote", "reason"],
        }

    def hookReply(self, item):
        article_id = item["id"]
        if article_id not in self.articles:
            raise ValueError("请使用今日更新中的文章编号。")
        quote = item["quote"].strip()
        if not quote or quote not in self.articles[article_id]:
            raise ValueError(f"第 {article_id} 篇里找不到这句话，请重新摘录。")
        self.inbox.put(item)
        return "已加入候选。"

builder.clits.add(Recommend, articles, inbox)
```

在创建 `Agent` 前登记工具并配置命令权限。Agent 通过命令行提交推荐，`hookReply()` 在你的 Python 进程里核对原文。摘错了，Agent 在这一轮里就能收到原因；摘对了，邮件程序可以立刻从 `inbox` 取走这条推荐，用原文库里的标题和链接排版。

想先跑通一次这样的交互？[逐题验算示例](examples/clitool_multiplication.py)把评测器缩小到一行乘法：答错了，程序就不给下一题。[自定义工具教程](docs/guide/06-clitool.md)则演示了怎样将审查意见核对到源码的具体行，再送进业务队列。

## 快速开始

需要 **Python 3.11+**。AgentRig 运行库只依赖 Python 标准库。先安装，再用交互式配置工具选择模型服务、模型和默认后端：

```bash
git clone https://github.com/acelych/agentrig.git
cd agentrig
./scripts/setup.py install
./scripts/config.py
```

在仓库根目录运行下面的 Python 示例。它把这份 README 交给 Agent，并在会话结束后读取回答：

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, Answer, Status

builder = AgentConfigBuilder.default().env.workspace(Path.cwd())
ctx = AgentContext()
with Agent(builder) as agent:
    result = agent.run(ctx, [Path("README.md"), "怎样让两个 Agent 从同一次讨论出发？"])

if result.status is not Status.SUCCEEDED:
    raise RuntimeError(result.status.name)
for turn in result.getTurns():
    if isinstance(turn, Answer):
        print(turn.content)
```

`AgentConfigBuilder.default()` 读取全局配置 `~/.agents/agentrig/config.json`。`workspace()` 指定工作目录，示例中的 `Path("README.md")` 指定随提示交给模型的文件。接下来可以试试[配置命令权限和工作区](docs/guide/01-configuration.md)。

### 选择执行后端

AgentRig 通过 Harness 适配不同的 Agent 产品。选择外部 CLI 时，请将对应程序放入 `PATH`。下表列出 [依赖清单](pyproject.toml) 中经过验证的版本，其他版本尚未确认。

| Harness | 运行环境 |
| --- | --- |
| `native` | 在独立的 `python -I` 子进程中运行模型循环，连接兼容 OpenAI API 的服务。使用 `run_command` 需要显式授权。 |
| `opencode` | 驱动 OpenCode CLI，核对会话导出后交付记录。已验证 OpenCode 1.19.4 至 1.19.5。 |
| `codex` | 驱动 Codex CLI，读取 JSONL 事件并从上下文重建历史。已验证 Codex 0.179.0。 |

团队已有自己的命令行助手？[接入新 Harness](docs/guide/05-extending-harness.md) 从一个具体的 CLI 协议开始，演示如何传入会话、识别不完整的回答并交付执行记录。

## 进一步阅读

- [使用指南](docs/guide/README.md)：从配置、执行、隔离到接入自己的后端和工具。
- [类型与接口参考](docs/guide/reference/README.md)：查找参数、返回值和使用约束。
- [设计契约](docs/AGENT.md) · [类模型](docs/mmds/agent-class-model.mmd) · [设计哲学](docs/PHILOSOPHY.md)：了解库的对象边界和设计取舍。
- [独立包迁移说明](docs/MIGRATION.md)：从 `kplibr.agent` 迁移到 `agentrig`。

<details>
<summary>安装选项与本地开发</summary>

```bash
./scripts/setup.py                  # 交互式管理菜单
./scripts/setup.py install -e       # 可编辑安装
./scripts/setup.py install --with-test  # 安装并引入测试依赖
./scripts/setup.py update           # 快进更新并刷新安装
./scripts/setup.py reinstall        # 强制重装
./scripts/setup.py uninstall        # 保留 ~/.agents/agentrig/ 配置
./scripts/setup.py status           # 查看安装状态
./scripts/config.py --show          # 查看脱敏配置
./scripts/config.py --validate      # 校验默认配置
python -m pytest -q                 # 本地回归，端到端测试使用模型替身
```

下游项目也可以在 `pyproject.toml` 中直接指定 Git 版本：

```toml
dependencies = [
    "agentrig @ git+https://github.com/acelych/agentrig.git@v0.2.2",
]
```

</details>
