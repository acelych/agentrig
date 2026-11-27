# Harness 产品与机制调研：建模前的证据

> 历史来源说明：本文按提取时原文保留，记录独立包形成之前在原 OpenLibr 仓库中的前期调研；文中提及的 KPLibrarian 与原应用背景仅代表当时调研语境。

调研日期：2026-11-01。目的：纠正未经调研便将现有 Runtime 接口、用户举例或几个组件当作完整 harness 定义的问题，为 [AGENT](../AGENT.md) 的用例与组成建模提供事实依据。本文是研究记录，不是新的产品规格或迁移授权。

## 1. 范围、来源与证据限制

- 阅读 OpenCode、Claude Code、pi、Hermes 的官方使用文档、扩展文档、架构说明，并核对可公开访问的部分源码；未安装或运行这些产品，不声称进行了实测。
- OpenCode 的在线文档当前区分 V1 与 V2，本轮查阅 `/docs/` 的 V1 页面；另读取 v1.19.4 的模型调用与请求准备源码。在线文档不能直接作为现有适配器版本全部能力的证明。
- pi 的旧 `badlogic/pi-mono` README 已指向 `earendil-works/pi`。本轮按新的官方仓库阅读，不据旧包名或旧版本印象判断功能。部分源码固定至 `6291b9bcc3ee9480c2caba8676fc2f6cd321eaa9`。
- Hermes 部分源码固定至 `944799abc0a8b23d24e59f320d1c48498789c87c`。移动网页／main 文档与固定源码分别引用，不假设始终同步。
- OpenCode v1.19.4 的 tag 查询结果为 `148842ef7cb1bc34192b3fff57d0f9721ab9c801`。只核对本轮列出的文件，不扩大为完整源码审计。
- Claude Code 依据官方文档，未声称读取其闭源运行核心。Hermes 官方用户故事汇编是案例线索，不是本次独立核验的成功效果。
- “本轮未核对”不等于产品没有该功能；四个样本也不能证明所有市场产品具有相同构成。

## 2. 从产品角色与交互目标观察

以下是可从资料找到的交互事实，先不强行归成固定 Actor 或一张“所有产品通用”的用例图。

### 2.1 使用者：开展、延续和改变工作

- **OpenCode** 的入门过程包括连接 provider、进入项目、初始化 AGENTS.md、询问代码、引用文件、先讨论计划再构建、撤销和重做。Agents 文档还允许使用者切换主 agent、显式调用子 agent，并在父子会话间导航。[O1][O2]
- **Claude Code** 支持提任务、补充信息、在工作过程中转向，以及新建、继续、分叉和回退会话。文档将文件检查、编辑、命令运行与验证描述为工作循环中的能力；这些不等同于调用方逐条执行底层 run API。[C1]
- **pi** 支持文件／图片输入、运行期间 steering、结束后的 follow-up、选择模型和思考等级；用户可在树状会话中选择分支、fork／clone，并手动压缩。`!` 的命令结果进入对话，`!!` 不进入，说明“执行过的操作”和“模型获得的内容”并不等同。[P1][P2]
- **Hermes** 不只通过终端交互，还通过消息平台工作；有跨会话记忆、技能、工具选择与定时交付。官方汇编收录研究、个人事务与业务操作等案例，不能把“修改源码”当作 harness 唯一工作类型。[H1][H2][H3]

**对用例建模的影响：** 应先分析人或应用为什么与软件交互、交互后要得到什么；会话导航、改变工作方向、提供材料、复用工作方法等可能是使用目标。观察、取消是实际功能，但仅列运行控制操作不足以覆盖产品。也不能机械地把文件名、内部循环或提示词装配步骤各画成一个用例。

### 2.2 配置、部署和组织维护：提供适用的工作能力

- OpenCode 可以配置特定 agent 的 prompt、model、permission 和主／子 agent 模式，并安装技能、自定义工具与插件。[O2][O3][O4]
- Claude Code 区分项目指导、output style、skills、MCP、hooks、subagents 和插件分发；来源有用户、项目和组织管理等范围，合并规则也不同。[C2]
- pi 支持配置模型、工具、提示词、资源与扩展；项目 trust 影响部分可执行资源的加载，但不等于所有文件读取或系统执行被隔离。[P3][P4][P5]
- Hermes 提供 persona、memory/profile、项目文件、工具集、平台、运行后端及消息入口配置。管理员可按平台定制提示，也有用于长期部署的 gateway。[H1][H4][H5]

**对用例建模的影响：** “配置维护者”是可能的角色，但不能未经分析就声称所有产品有同一种管理员或账号权限模型。哪些配置由最终使用者完成、哪些由项目维护者或部署者完成，需要结合本 package 的使用场景确认。

### 2.3 扩展开发者与嵌入应用：不能遗漏的另一类使用者

- OpenCode 插件可以注册工具，订阅生命周期，修改工具调用、系统提示和压缩输入；插件的模型可见工具说明、参数约束与 execute 是不同要素。[O4][O5]
- pi SDK 可以替换 SessionManager、ResourceLoader、SettingsManager、工具与模型服务；扩展还能改变 context、provider request、工具参数／结果和 UI，并不只是在会话前拼接一段 prompt。[P3][P4]
- Hermes 插件／注册机制承载工具、hooks 等，context engine 还可以提供自己的工具并替换单次请求所选内容。[H4][H6][H7]
- Claude Code 通过 skills、MCP、hooks、subagents、plugins 提供不同扩展面；它们分别对应知识／工作方法、外部连接、事件行为、隔离工作和资源分发，不能都压成 tools。[C2]

**对用例建模的影响：** 若本 package 面向下游复用，“嵌入与扩展”应调查为真实外部使用目标。它与终端使用者、配置维护者的目标不同，不应仅因当前 KPLibrarian 是唯一调用方而遗漏；但是否作为独立 Actor、开放哪些能力，仍需讨论。

## 3. 关键机制的产品对照

| 观察维度 | OpenCode | Claude Code | pi | Hermes |
| --- | --- | --- | --- | --- |
| 任务交互与工作方式 | 主 agent／子 agent；计划、构建及特定工作角色 [O1][O2] | 连续交互、工具行动和验证；工作模式、子 agent [C1][C2] | 多轮工作、steering／follow-up；README 明确不默认内置 plan mode／subagents，可扩展 [P0][P1] | 终端与消息平台、委派、定时任务 [H1][H3] |
| 指导与发现 | 基础 prompt、项目 instructions、技能工具描述 [O2][O3][O6] | CLAUDE.md、output style、技能描述、系统附加提醒 [C1][C2] | 基础指导、项目文件、工具指导、技能描述与扩展 sections [P6][P7] | identity、项目文件、技能索引、memory/profile、平台／环境信息 [H5][H8] |
| 当前请求的形成 | system、messages、tools 先准备，再按 provider 路径转换；插件可变换 [O5][O6] | 文档说明历史、文件、命令输出、技能、持久指导、memory 等占用 context [C1][C2] | 当前分支、变换、消息转换、请求前准备、provider 序列化；有不同 hook [P2][P4][P8] | 缓存 prompt 与 API-call-time 追加分离；可插拔 request context selection [H5][H7] |
| 会话与当前模型输入 | 原生会话与消息参与请求，具体持久化细节本轮未全面核对 | JSONL 历史、继续／fork、文件 checkpoint 与对话分别管理 [C1] | 持久树不等于活动分支，也不等于压缩后发给模型的投影 [P2][P3] | 持久历史、压缩和单次请求投影有不同生命周期 [H4][H7] |
| 技能发现和正文 | 可用技能名称／说明出现在 skill 工具描述；正文按需加载 [O3] | 默认在启动时有描述，正文按需；特定配置可不暴露描述 [C2] | 依工具可达性生成 skills section；全文按需加载 [P6][P7] | 技能索引与固定自动加载技能的放置不同，正文还可由技能工具取得 [H5][H8] |
| 工具提供与执行 | 内置、自定义／插件工具；定义、参数及执行；有原生 permissions [O2][O4] | 内置、MCP、子 agent 等；permission、hook、部分 shell sandbox 是不同机制 [C1][C2][C3] | 可执行工具与模型声明可区分；有参数、执行、hook 和结构化反馈 [P4][P8] | schema、handler、可用性检查、toolsets、调度；部分工具由 loop 截获 [H6][H9] |
| 环境与隔离 | 原生 permission 不等于本应用提供的 bwrap；本轮不据文档推断统一 OS 沙箱 | 官方 Bash sandbox 仅覆盖 shell 及其子进程，Read／Edit／MCP／hooks 等在外 [C3] | 默认沿用进程 OS 权限；可将整体或部分工具放入外部隔离环境 [P5] | local／容器／SSH／云等 terminal backend，不是全部工具统一执行后端 [H4][H6] |
| 运行时扩展 | 系统／消息／工具／压缩等 hooks [O4][O6] | 指导、技能、MCP、hooks、子 agent、插件各有作用面 [C2] | prompt／context／provider／tools／session／UI 可扩展 [P4] | plugins、memory provider、context engine、平台与工具 backend [H4][H6][H7] |

该表是有出处的样本观察，不是公共接口清单，也不要求我们的首版实现这些功能的并集。

## 4. 需要纠正的组成认识

### 4.1 不应给 context 下一个两项相加的封闭定义

**事实：** pi 的可持久化会话树、活动分支、上下文变换后的 AgentMessage、转换后的模型消息及最终 provider 请求不是同一对象。[P2][P3][P8] Hermes 明确区分缓存 system prompt、ephemeral overlays、当前请求选择与持久历史，context engine 的 select_context 返回 request-only 内容，不修改 session DB。[H5][H7] OpenCode 的 request 准备还区分 system、messages、tools、model options、headers 和 provider 特殊路径。[O6]

**分析：** always-on、多轮对话等是重要线索，但不能由用户举例推导“context = A + B”，也不能通过补一个“其他”框就证明穷尽。应先明确讨论的是来源、持久记录、会话工作状态、某轮模型可见内容，还是实际网络请求，以及它们的转换和所有权。

**待讨论：** 我们的公共层需要表达哪几个层面？哪些由原生 harness 自持、只验证交付契约？不能因自研实现需要完整内部消息状态，就要求所有外部适配器导出同一份历史。

### 4.2 always-on 是持续交付的要求，不是所有产品相同的存储槽位

**事实：** OpenCode 的 skill 索引在工具描述中。[O3] pi 的 system-prompt 源码还根据所选工具生成工具规则、技能发现提示、项目上下文与 cwd；可用工具变更会影响提示词和可执行能力。[P7][P8] Claude Code 有按路径装载规则、按需技能与后续 system reminders。[C1][C2] Hermes 有冻结快照与重建边界、每次请求附加信息等不同生命周期。[H5][H8]

**分析：** 持续生效、每轮重投、原生 system role、供应商前缀缓存、磁盘文件和信息永不变化是不同问题。system prompt、skills-cue、AGENTS.md 是来源或内容形态的例子，不能直接等同于跨产品固定的一组字段。

**待讨论：** 需要承诺的是持续可用、来源可追溯、更新生效时机，还是替换原生指导的精确能力？原生实现不提供某种保证时，应如何说明能力边界？

### 4.3 tools 不只是一组执行函数，exec-env 也不自动约束全部工具

**事实：** pi 的 AgentToolResult 区分送给模型的 content、供 UI／调用方用的 details，以及不送给模型的 structuredContent；返回失败可以抛异常或设 isError。[P8] Hermes handler 接口要求 JSON string，其文档要求返回错误信封；registry 自己也包装异常，部分带会话状态的工具并不按普通 handler 路由。[H6][H9] 这些不是同一工具结果协议。

Claude Code 的 Bash sandbox 官方明确不覆盖文件工具、hooks、MCP 等。[C3] pi 的扩展在宿主进程内运行；工作目录和项目 trust 不是 OS 隔离边界。[P4][P5] Hermes 的 terminal backend 是 terminal 能力的后端，不代表 web、browser、memory 等所有工具都经同一执行环境。[H6]

**分析：** 需分别认识模型可见定义、实际可执行能力、选择与发现、参数约束、调用拦截、审批、执行位置、结果投影和副作用。不能把它们全部画成 tools → exec-env 就宣布边界成立；也不能把所有工具协议统一为某个产品的 JSON 字符串。

**待讨论：** 本 package 提供哪些内置工具、允许什么扩展、哪些路径需要隔离、哪些依赖原生产品；公共模型是否只声明实际保障，不为外部实现虚构统一沙箱。

### 4.4 会话、记忆、技能、任务与运行状态不能混作一个“上下文”

**事实：** pi 的会话树包含分支、压缩、模型变更与扩展条目，只有选定投影进入某次请求。[P2][P3] Hermes 同时有会话历史、跨会话 memory/profile、技能积累和外部 recall。[H1][H5] Claude Code 区分会话历史、auto memory、项目指导与文件 checkpoint。[C1]

**分析：** 能保存、能被发现、已进入当前请求、能恢复工作和已完成业务任务，不能互相替代。现有 sessionID／ContextPlan／SubmissionReceipt 各自覆盖某个边界，不是整个产品的组成模型。

### 4.5 扩展机制和产品范围的差异必须保留

pi 默认不内置 plan mode／subagents；OpenCode 和 Claude Code 则将其作为显著产品能力。[P0][O2][C2] Hermes 强调跨渠道、长期记忆、定时与部署形态。[H1][H4] 我们需要分析这些差异，而不是将任一产品当作全部 harness 的标准答案，或取功能并集增加一批公共抽象。

## 5. 源码核对与文档歧义

| 核对点 | 读取依据 | 可确认内容与限制 |
| --- | --- | --- |
| pi 工具结果及 context 类型 | 固定提交的 packages/agent/src/types.ts [P8] | 具备 content／details／structuredContent、可扩展消息、convertToLlm／transformContext 等边界；不是“所有状态直接送给模型” |
| pi 提示词组织 | 固定提交的 packages/coding-agent/src/core/system-prompt.ts [P7] | 所选工具影响提示、rules、skills；有项目文件、附加 sections 和 cwd，按 section 生成差异更新；不等于我们的新接口应复制这些字段 |
| Hermes 缓存 prompt | 固定提交的 agent/system_prompt.py [H8] | 普通 skills index 在 volatile tier，固定 auto-load 技能在 stable tier；memory/profile、插件、平台／运行提示各有位置和生效边界 |
| Hermes 每请求选择 | agent/context_engine.py [H7] | select_context 为单次请求投影，文档和代码注释强调不修改持久历史；单次选择与压缩分开 |
| OpenCode 输入与执行 | v1.19.4 session/llm.ts、session/llm/request.ts [O5][O6] | 模型选择、agent 指导、system、messages、tools、permission 与插件变换共同参与调用；不同 provider 的 system 投递路径有区别 |

已发现需要谨慎引用的地方：

- Hermes Prompt Assembly 页面一处将 skills 称为 stable，另一处将 skills index 列入 volatile；源码区分 `_auto_load_parts` 和 `_skills_prompt`。因此本文按源码分别描述，不将网页简述升级为通用层次规则。
- pi agent README 强调工具错误应抛出；固定源码还支持结果 isError。研究不能把单一说明段当作全部接口。
- Hermes README 与架构页的工具／后端数量不完全一致，本研究不以这些数字作设计依据。
- Claude Code、pi、Hermes 均有各自的压缩、重试或内容限制策略。记录它们不意味着修改本仓库已经确认的“不设预算门禁、不静默裁剪必需材料、不默认自动重试”等规则。

## 6. 对当前 AGENT 文档的修正与后续讨论

需要撤回的是：将用户举例写成完整组成定义；将一次 run 的生命周期当作产品主体；仅凭现有类名确定用例；把所有工具画成统一受 exec-env 约束；把技能发现默认塞入同一个常驻文本区。

保留已经确认的工作方向：纯上游 package，agent／harness／exec 集中，消除应用依赖，具体实现依赖公共抽象，复用已有设施。产品资料不代替我们的需求决策，也不授权大规模重做。

下一轮建模需要有依据地讨论：

1. **角色与目标：** 使用者、配置／部署维护者、扩展／嵌入开发者分别要通过本 package 完成什么？角色按交互目标分析，不强加组织结构或新权限系统。
2. **范围：** 哪些已有能力继续由原生产品提供，哪些是公共层必须可表达的契约，哪些只需在自研实现内部实现？
3. **信息模型：** 区分来源与指导、持久历史、当前会话状态、单次模型输入、工具定义与结果投影；不先宣称任何一组分类完备。
4. **环境模型：** 说明实际执行位置及约束覆盖对象，避免把某个 shell 沙箱等同整个 harness 隔离。
5. **现有模型缺口：** 依据上述用例与信息／执行路径核对类图，缺什么才补什么，不由类图倒推产品功能。

这里不再提交一张新的“最终用例图”或完整组成图；先提供可核查事实和差异，作为继续讨论的依据。

## 7. 来源索引

以下页面均在本次调研中实际读取。移动页面记录访问日，固定源码链接提供复核锚点；未逐页存储网页快照。

### OpenCode

- [O1] 官方 [Intro](https://opencode.ai/docs/)：项目初始化、计划／构建、文件输入、撤销／重做。
- [O2] 官方 [Agents](https://opencode.ai/docs/agents/)：主／子 agent、配置、角色与切换。
- [O3] 官方 [Agent Skills](https://opencode.ai/docs/skills/)：skill 工具描述中的发现索引、权限与按需正文。
- [O4] 官方 [Plugins](https://opencode.ai/docs/plugins/)：工具、hooks、系统／压缩变换。
- [O5] v1.19.4 [session/llm.ts](https://github.com/anomalyco/opencode/blob/148842ef7cb1bc34192b3fff57d0f9721ab9c801/packages/opencode/src/session/llm.ts)：模型执行与工具流。
- [O6] v1.19.4 [session/llm/request.ts](https://github.com/anomalyco/opencode/blob/148842ef7cb1bc34192b3fff57d0f9721ab9c801/packages/opencode/src/session/llm/request.ts)：提示词、messages、tools、插件与 provider 请求准备。

### Claude Code

- [C1] 官方 [How Claude Code works](https://code.claude.com/docs/en/how-claude-code-works)：工作循环、会话、context、memory 与交互。
- [C2] 官方 [Extend Claude Code](https://code.claude.com/docs/en/features-overview)：指导、技能、MCP、hooks、子 agent 和插件的不同作用面。
- [C3] 官方 [Configure the sandboxed Bash tool](https://code.claude.com/docs/en/sandboxing)：shell 隔离对象及在外部运行的工具／进程。

### pi

- [P0] 官方 [README](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/README.md)：产品定位和默认不内置的功能。
- [P1] 官方 [Usage](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/usage.md)：任务、输入、steering、模型、会话与命令输出。
- [P2] 官方 [Sessions and Context](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/sessions.md)：持久树、分支、压缩和发送内容。
- [P3] 官方 [SDK](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/sdk.md)：嵌入、资源替换与服务所有权。
- [P4] 官方 [Extensions](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/extensions.md)：context／provider／tools／session／UI 扩展。
- [P5] 官方 [Security](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/security.md)：工具、扩展、项目 trust 与隔离边界。
- [P6] 官方 [How Pi Works](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/how-pi-works.md)：工作循环、请求和资源组织。
- [P7] 固定源码 [system-prompt.ts](https://github.com/earendil-works/pi/blob/6291b9bcc3ee9480c2caba8676fc2f6cd321eaa9/packages/coding-agent/src/core/system-prompt.ts)：提示词构造与 section 差异。
- [P8] 固定源码 [agent/types.ts](https://github.com/earendil-works/pi/blob/6291b9bcc3ee9480c2caba8676fc2f6cd321eaa9/packages/agent/src/types.ts)：工具结果、消息、context 与循环扩展点。
- [P9] 官方 [Agent Core README](https://github.com/earendil-works/pi/blob/main/packages/agent/README.md)：消息流、请求准备和工具循环说明。

### Hermes

- [H1] 官方 [README](https://github.com/NousResearch/hermes-agent/blob/main/README.md)：入口、记忆、技能、配置和运行后端。
- [H2] 官方 [User Stories & Use Cases](https://hermes-agent.nousresearch.com/docs/user-stories)：收录的使用场景，非本次独立效果验证。
- [H3] 官方 [Architecture](https://hermes-agent.nousresearch.com/docs/developer-guide/architecture)：入口、gateway／cron、会话与扩展。
- [H4] 同一 [Architecture](https://hermes-agent.nousresearch.com/docs/developer-guide/architecture) 的 Major Subsystems／Directory Structure：职责位置与机制对照。
- [H5] 官方 [Prompt Assembly](https://hermes-agent.nousresearch.com/docs/developer-guide/prompt-assembly)：缓存层与单次请求附加、指导与 memory 来源。
- [H6] 官方 [Tools Runtime](https://hermes-agent.nousresearch.com/docs/developer-guide/tools-runtime)：定义、可用性、调度、toolsets、后端。
- [H7] 已读取 [context_engine.py](https://github.com/NousResearch/hermes-agent/blob/main/agent/context_engine.py)：单次请求选择、压缩与生命周期，读取 main 版本。
- [H8] 固定源码 [system_prompt.py](https://github.com/NousResearch/hermes-agent/blob/944799abc0a8b23d24e59f320d1c48498789c87c/agent/system_prompt.py)：实际 tier 构造、技能与 memory、重建边界。
- [H9] 官方 [Adding Tools](https://hermes-agent.nousresearch.com/docs/developer-guide/adding-tools)：工具开发者契约，区分内置工具和插件。
