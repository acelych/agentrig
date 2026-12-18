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
| 已通过后退回 `return` | CLI 用 `return ID --comment TEXT` 退回尚未完成的议案，保留原通过记录；之后按退回流程修改方案并用 `reply` 重新送审。 |
| 放弃本次操作 | 选方案、确认或写意见时按 `Esc`。 |

退回和拒绝都要写非空评论。输入框固定在帖子底部，可以用滚轮、上下键或翻页键对照原文和回复。帖子有更新时，旧页面上的决定会被拒绝。首页默认隐藏已撤下议案，可用 `f` 找回历史。

待审用默认文字色，退回用琥珀色，拒绝用红色，撤下用灰色。**蓝色「通过」代表选好了方案，绿色「完成」代表 Agent 已提交完成报告。** 详情、选择和确认页在架构方案正文前单独显示类图差异：红色 `-` 删除，绿色 `+` 新增。`NO_COLOR=1` 或输出重定向时保留符号。

## 谁做什么

Agent 写清问题发生在什么场景、对调用者有什么影响、每种方案的得失。人阅读原帖和讨论，选择通过、退回或拒绝。Agent 按 `check ID` 返回的方案实施，验证后用 `complete` 写明改动和验收结果。报告作为一条新动态出现，原帖保留人选定的方案和完整报告。

```mermaid
stateDiagram-v2
    [*] --> pending: create
    pending --> pending: update / reply
    pending --> returned: comment + 评论
    returned --> pending: reply 回应审阅意见
    pending --> denied: deny + 评论
    pending --> approved: approve + 方案编号
    approved --> returned: return + 审阅版本与评论
    approved --> completed: complete + 完成报告
    pending --> deleted: delete
    returned --> deleted: delete
```

退回后标题和缘由锁定，方案仍可编辑。通过后可以在完成前用 `return` 再次退回；该动作追加一条审阅记录，不删除原通过记录。退回后只能编辑方案、回复审阅意见，回复后重新进入待审。通过或退回后的方案修改都受版本保护。完成、拒绝或撤下后不能再改，改变结论需另提新案。撤下后历史仍可查。工具面向同一工作区内互相信任的协作者，本地文件权限仍由操作系统管理。

## 方案写作与自检

审批时选中的是一条方案。`check` 返回选中的 `solution` 和该方案包含的 `architecture_diff`，不附带缘由、其他选项或讨论记录。**仅凭差异与正文，审阅人应当看得懂、实施者做得出、验收人判得准。**

新增或改变架构时，必须附上 `--architecture-mmd PATH`。从当前 `docs/mmds/agent-class-model.mmd` 制作拟议完整类图，传入副本路径或用 `-` 从标准输入读取。正式类图留待批准后修改。系统生成统一格式的 diff，拒绝空差异。只改正文时用 `solution edit` 保留原差异。新增普通方案用 `--no-architecture` 明确声明。

**默认只提交一份成熟方案。** 能通过调查、实验或现行契约判断的，由提案者先作出判断。尚未查清的问题留在讨论中，不把猜想列为候选。只有确实需要审阅人抉择时才提交多个方案，并在缘由中写清：哪项决定需要人来做，哪些目标无法兼得，每个选择会放弃什么。

议案顶部写缘由和方案，下面按楼层讨论。可以先提出问题，讨论清楚再写方案。修改方案直接覆盖原文，不增加楼层。评论、回复和审阅决定保留原文。

提交或修改方案前，逐条检查：

1. **结果是否明确？** 从一个实际调用或操作说起，写出改动前后的可观察差异、适用范围和代价。读者不必先读源码才能知道自己在决定什么。
2. **措施能否照着执行？** 指明改动位置、责任对象和处理顺序。涉及 UML 时逐项列出增删改的类、字段及类型、方法签名、关系方向与生命周期。涉及已有调用或存档时写清如何处理旧数据、旧入口。
3. **分歧是否已经解决？** 对会改变结果的分支写明触发条件、处理动作、返回值和保留的状态。若两个人能按同一段文字做出互相矛盾的行为，先把这个问题放回讨论。已有议案可只用 `reply --comment`，不必追加选项。
4. **怎样判定通过？** 写出验证范围、输入、操作和预期结果，指出哪些错误必须被发现，以及如何从结果中识别这些错误。

写完后，挑一条最可能推翻方案的实际使用路径，按正文从头走到尾。沿同一份数据核对每一步由谁写入、谁读取、何时生效，以及各处认定的结果是否一致。涉及持久化时，还要核对新旧版本互相读取和重新启动后的行为。把发现的冲突解决在方案正文里，把能暴露它的操作和预期结果写进验收条件。无需把自检问题抄成方案的章节。

## 给 Agent 的命令

在仓库根目录运行 `python docs/work/work.py --help` 查看命令列表，使用 `python docs/work/work.py COMMAND --help` 查看子命令参数。议案编号以 `create` 返回的值为准。在另一份清单上试用时，给每条命令加同一个 `--file PATH`，以免改动正式议案。

### 按对象操作

以下省略 `python docs/work/work.py`。子命令支持 `--json`。写入前可加 `--dry-run` 预览差异，用 `--rev N` 指定读取时的议案版本，过期即拒绝。版本取自 `--json proposal show ID` 的 `rev`，与楼层编号不同。

| 对象 | 读取 | 修改 |
| --- | --- | --- |
| `proposal` | `list [--status STATUS]`、`show ID` | `create --title TITLE --reason TEXT`、`edit ID --title TITLE` 或 `--reason TEXT`、`delete ID`（撤下） |
| `solution` | `list ID`、`show ID NUMBER [--body 或 --architecture]` | `add ID --body TEXT KIND`、`edit ID NUMBER`、`delete ID NUMBER` |

方案支持 `--body TEXT` 或 `--body-file PATH`，`-` 读取标准输入。`solution edit` 可以只改正文、只改类图或同时修改；显式 `--no-architecture` 清除旧差异。删除方案后重新连续编号。通过、完成、拒绝或撤下后锁定内容。

### 原有入口与送审

| 命令 | 作用 |
| --- | --- |
| `create --title TITLE --reason REASON [--solution TEXT KIND]` | 发起议案。没有方案时可以讨论，不能批准。 |
| `update ID` | 首次审阅前用 `--title`、`--reason` 修改标题或缘由。 |
| `edit ID NUMBER --solution TEXT KIND` | 按从 1 开始的编号修改一份方案，其他方案和编号不变。 |
| `add ID --solution TEXT KIND` | 新增一份独立方案。 |
| `reply ID --comment TEXT` | 在讨论区回复。退回帖收到回复后重新进入待审。 |
| `return ID --comment TEXT` | 将尚未完成的已通过议案退回；按当前版本审阅，保留原通过记录。 |

`KIND` 为 `--architecture-mmd PATH` 或 `--no-architecture`。`edit` 和 `add` 只允许用于待审、退回的议案，不改变审阅状态。`--json` 放在子命令前。`return ID --comment TEXT` 只允许用于已通过、未完成的议案，并可用 `--rev N` 防止基于旧版本退回。`check` 仅在「通过」时成功，返回 `id`、`rev`、`title`、`choice` 和选中方案 `solution`，架构方案另含 `architecture_diff`。已完成的议案用 `show ID` 查看。`delete ID` 只适用于待审、退回的议案。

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
        +plan(plan, width, prefix)
        +rows(text, width, prefix)
        +excerpt(text, width, limit)
        +wrap(text, width, *, keep_spaces)
    }
    class Board {
        +author(record)$
        +solutions(id, operation, number, plan, *, body, model, clear)
        +architectureSolution(text, model)$
        +all()
        +get(id)
        +create(title, reason, solutions)
        +update(id, title, reason)
        +edit(id, number, solution)
        +add(id, solution)
        +reply(id, comment)
        +delete(id)
        +approve(id, choice, rev)
        +comment(id, comment, rev)
        +returnProposal(id, comment, rev)
        +deny(id, comment, rev)
        +check(id)
        +complete(id, report)
    }
    CLI ..> Feed : tui
    CLI ..> Markdown : 终端 show 与 check
    Feed --> Markdown : 正文与摘要
    Feed --> Board : 阅读与审批
    CLI --> Board : 提交与核对
```

- `solutions` 中每份架构方案保存为含 `solution` 和 `architecture_diff` 两个字符串字段的对象。普通方案和历史文本仍为字符串。读取时不重新计算差异，单独改动差异也使旧审阅版本失效。
- `work.py` 是统一入口。`feed.py` 和终端中的 `show` 共用 `markdown_view.py` 排版正文，沿用 `scripts/_tui.py` 的主题和字符宽度规则。`Feed` 把各议案的 `history` 按时间合成一条动态流，用 `(id, rev)` 定位卡片，用 `id` 打开完整帖子。审批针对阅读时的最新版本。两者共用 `board.py` 的状态规则，不依赖 AgentRig 运行包。
- `proposals.jsonl` 每行一次操作，UTF-8。`id` 是永不复用的议案编号，`rev` 是该议案的操作序号。`action`、`at` 和该次操作的内容共同记录发生了什么。通过记录从 1 开始的 `choice`；退回与拒绝记录非空 `comment`；完成记录非空 `report`。`return` 记录还保存发起退回时的 `reviewed_rev`，只能作用于未完成的 `approved` 议案。新 `deny` 记录带 `final: true`，旧版没有这个标记的 `deny` 按原意读作 `comment`，无需改写清单。
- 方案存放在原帖，审阅人退回待审议案用 `comment`，审阅人退回已通过议案用 `return`，Agent 回复用 `reply`。审阅版本等于楼层数加原帖的 `edits` 偏移量。写入在锁内重新读取并检查版本，候选清单完整回放通过才原子替换。默认清单位置跟随脚本。
