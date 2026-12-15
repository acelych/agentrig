# AgentRig · 设计议事厅

在仓库根目录执行 `python docs/work/work.py` 审阅议案。也可显式传 `tui`。需要 Python 3.11+ 和 POSIX 系统，仅使用标准库。

## 审阅

首页是一条时间线，最新动态在上。发帖、修订、回复和审阅各占一张卡片。例如，审阅人退回第 2 案，首页就会出现一张带退回意见的卡片，下方引用第 2 案的原帖。原帖仍在它发布时的位置。

用滚轮浏览，左键点卡片或引用，从标题开始阅读完整议案、当前方案和整串讨论。也可以按 `↑` / `↓` 选卡片，`Enter` 打开。点左上角「返回时间线」或按 `Esc` 回到原来的位置。鼠标操作需要终端支持 SGR 鼠标报告。

原帖和引用使用相同的议案编号，例如 `#2`。时间线上按 `Home` / `End` 选中最新或最早的动态。点回复进入详情后，按 `t` 跳到那条回复，`Home` 回到标题。长帖用空格向下翻页、`b` 向上翻页。

`f` 按议案**当前状态**筛选整串动态，`r` 刷新，`q` 退出。比如退回后已补充的议案，筛选「待审」时也能看到当初的退回意见。

详情页和终端中的 `show ID` 按 Markdown 排版缘由、方案、回复、审阅意见和完成报告。可以用 `##` 分节，用 `**粗体**` 标重点，用反引号标出 API。也支持列表、引用、分隔线、链接和表格。代码块可用三个反引号围住，或每行缩进四个空格。

窄屏下，表格放不下时按行列出各列的名称和值。代码左边的 `┃` 表示新的一行，`┊` 表示上一行的延续。时间线显示简短摘要。`--json` 和重定向的 `show` 输出保留 Markdown 原文。

| 在待审帖详情中 | 操作 |
| --- | --- |
| 通过 `approve` | 按 `a`，用 `↑` / `↓` 或数字 `1` 至 `9` 选择方案。按 `Enter` 查看确认页，再按 `y` 通过。此时等待 Agent 实施。 |
| 退回 `comment` | 按 `c` 写明还需讨论或补充什么，`Enter` 提交。Agent 可在原帖补充后再次送审。 |
| 拒绝 `deny` | 按 `d` 写明否决原因，`Enter` 提交。议案到此结束。 |
| 放弃本次操作 | 选方案、确认或写意见时按 `Esc`。 |

退回和拒绝都要写非空评论。输入框固定在帖子底部，可以用滚轮、上下键或翻页键对照原文和回复。帖子有更新时，旧页面上的决定会被拒绝。首页默认隐藏已撤下议案，可用 `f` 找回历史。

待审用默认文字色，退回用琥珀色，拒绝用红色，撤下用灰色。**蓝色「通过」代表选好了方案，绿色「完成」代表 Agent 已提交完成报告。** 颜色只用于短状态标记，`NO_COLOR=1` 时仍可按文字辨别。

## 谁做什么

Agent 写清问题发生在什么场景、对调用者有什么影响、每种方案的得失。人阅读原帖和讨论，选择通过、退回或拒绝。Agent 按 `check ID` 返回的方案实施，验证后用 `complete` 写明改动和验收结果。报告作为一条新动态出现，原帖保留人选定的方案和完整报告。

```mermaid
stateDiagram-v2
    [*] --> pending: create
    pending --> pending: update / reply
    pending --> returned: comment + 评论
    returned --> pending: reply 补充说明或增加方案
    pending --> denied: deny + 评论
    pending --> approved: approve + 方案编号
    approved --> completed: complete + 完成报告
    pending --> deleted: delete
    returned --> deleted: delete
```

退回后不能改写原帖。通过后锁定选定方案，只能追加一次完成报告。拒绝或完成后不能再改，改变结论需另提新案。撤下后历史仍可查。工具面向同一工作区内互相信任的协作者，CLI 不提供人工审阅命令；本地文件权限仍由操作系统管理。

## 给 Agent 的命令

以下用编号 `1` 示意，实际使用 `create` 返回的编号。在另一份清单上试用时，给每条命令加同一个 `--file PATH`，以免改动正式议案。

```bash
python docs/work/work.py create --title '标题' --reason '具体场景和影响' --solution '方案一及代价' --solution '方案二及代价'
python docs/work/work.py list --status pending
python docs/work/work.py show 1
python docs/work/work.py update 1 --reason '第一次审阅前修订背景'
python docs/work/work.py reply 1 --comment '补充调用示例' --solution '第三种方案'
python docs/work/work.py list --status approved
python docs/work/work.py --json check 1
python docs/work/work.py complete 1 --report '按选定方案修改了读取流程；已验证重复读取和取消后重试。'
python docs/work/work.py list --status completed
```

`--json` 放在子命令前。`check` 仅在「通过」时成功，返回 `id`、`rev`、`title`、`choice` 和选中方案 `solution`。已完成的议案用 `show ID` 查看，避免重复实施。`update --solution` 替换整组方案；`reply --solution` 在原编号后追加。`delete ID` 只适用于待审、退回的议案。

## 工具蓝图

```mermaid
classDiagram
    class CLI {
        +run()
    }
    class Feed {
        +run()
    }
    class Markdown {
        +rows(text, width, prefix)
        +excerpt(text, width, limit)
        +wrap(text, width, *, keep_spaces)
    }
    class Board {
        +all()
        +get(id)
        +create(title, reason, solutions)
        +update(id, title, reason, solutions)
        +reply(id, comment, solutions)
        +delete(id)
        +approve(id, choice, rev)
        +comment(id, comment, rev)
        +deny(id, comment, rev)
        +check(id)
        +complete(id, report)
    }
    CLI ..> Feed : tui
    CLI ..> Markdown : 终端 show
    Feed --> Markdown : 正文与摘要
    Feed --> Board : 阅读与审批
    CLI --> Board : 提交与核对
```

- `work.py` 是统一入口。`feed.py` 和终端中的 `show` 共用 `markdown_view.py` 排版正文，沿用 `scripts/_tui.py` 的主题和字符宽度规则。`Feed` 把各议案的 `history` 按时间合成一条动态流，用 `(id, rev)` 定位卡片，用 `id` 打开完整帖子。审批针对阅读时的最新版本。两者共用 `board.py` 的状态规则，不依赖 AgentRig 运行包。
- `proposals.jsonl` 每行一次操作，UTF-8。`id` 是永不复用的议案编号，`rev` 是该议案的操作序号。`action`、`at` 和该次操作的内容共同记录发生了什么。通过记录从 1 开始的 `choice`；退回与拒绝记录非空 `comment`；完成记录非空 `report`。新 `deny` 记录带 `final: true`，旧版没有这个标记的 `deny` 按原意读作 `comment`，无需改写清单。
- 审阅期间有人更新，旧页面不能批准新的内容。写入前在文件锁内重新读取并核对版本；损坏的记录要报出行号，禁止跳过后继续写。默认数据文件位置跟随脚本，可在子命令前用 `--file PATH` 指向另一份清单。
