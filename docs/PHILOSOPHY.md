# 设计哲学与设计模式

[AGENT](AGENT.md) 与 `docs/mmds/agent-class-model.mmd` 定义 AgentRig 的结构和公开契约。本文专门阐明其背后的两块基石：

1. **软件本体论与设计哲学**：系统里到底存在哪几种根本不同的对象，它们的边界、时间性与转化规则是什么。
2. **设计模式体系**：这套本体论如何落成具体的类结构、接口形态与反模式红线。

本项目采用模型驱动开发（MDD）。好的架构不是靠越积越厚的禁令清单打补丁，也不是写完代码后再套模式名词；它应当从清晰的存在论分界出发，让对象划分、生命周期和模式选择像推论一样自然成立。

---

## 一、软件本体论与设计哲学

软件工程中绝大多数架构腐化，归根结底都是**范畴错位（Category Mistake）**——把两种存在方式完全不同的东西塞进同一个类，或者把适用于一种存在的操作强加到另一种存在上。

### 1.1 根本二分：对人与对事，以及动静的反差

本项目的整体设计，建立在一条贯穿始终的二分线上：**面向“人”的符号配置世界**，与**面向“事”的现实运行世界**。

这一二分在 `ConfigBuilder` 与 `AgentConfig` 的关系中体现得最尖锐，也隐藏着一个容易被看反的张力：

- **表面上看，`ConfigBuilder` 在不断被修改（像“动”），`AgentConfig` 被冻结了（像“静”）；但在本体上，二者的动静恰恰相反。**
- **`ConfigBuilder` 面向的是“人”（调用方、配置维护者）**。蓝图的复制与编辑不创建临时目录、不起进程、不启动工具服务；产品默认导入中的探测遵循第 2.2 节的执行边界。静态性约束的是构造行为与资源所有权。`clits` 可以记录下游提供的 Python 类型和参数引用，但不接管队列、连接等业务对象的生命周期。内存蓝图因此可以比配置文件表达更多内容。
- **`AgentConfig` 面向的是“事”（运行期、文件系统、沙箱、真实进程）**。跨过 `build()` 的那一刻，对象就真正进入了混乱、运动且充满偶然性的现实世界——要按需物化专属临时工作区、合并当前产品的必需白名单路径、承载资源占用与释放的真实生命周期。**正因为它身处混乱与运动之中，才必须在进入运行世界的那一瞬间把它的结构骨架和变化范围严严实实地约束起来**：它可以在运行期管理活资源，但它的可能性空间被永久封闭在当初那套 `ConfigBuilder` 的字段组合之内，绝不会在运行中凭空长出新字段、偷偷换模型或暗中扩大白名单。

把这一层本体关系立住，整条配置链的核心性质就全部自然推演出来了：

- **为什么 `AgentConfig` 直接携带 `builder` 快照**：就像活细胞体内携带自己的 DNA，每一个动态的 `AgentConfig` 在 `build()` 时克隆并公开保存一份独立的 `AgentConfigBuilder` 快照（`cfg.builder`）。静态蓝图输入（`workspace`、`paths`、`env_vals`、`mode`、单个 `provider`与 `model`）唯一留在 `cfg.builder` 中；运行态的 `EnvConfig` 不再重复保存静态副本，只保留生效的 `workspace`、`owns_workspace`、`paths`、`owned_paths`、`mode` 与 `getEnv()` 等运行态；运行态 `ProviderConfig` 只保留本次生效的单个 `spec` 与 `model`。需要派生新配置、换模型或换产品时，直接经 `AgentConfigBuilder(cfg.builder)` 克隆一份新蓝图修改并重新构建，活资源句柄、运行期动态环境变量与上一个产品的自动附加路径自然隔离。
- **为什么静态文件读写绝不能经过动态 `Config`**：读写静态蓝图文件（`save(path)` / `load(path)`）或加载全局默认配置（`default()` / `getProviderList()`）是“人与静态蓝图”的交互，和启动一个活 Agent 无关。项目早期曾让 `AgentConfig` 兼任文件编解码（原 OpenLibr 历史基线 `f165504`），导致还没有任何 Agent 时，调用方却必须先构造出一个运行时 `AgentConfig` 再退回静态输入——这是典型的范畴倒置。
- **这条二分横向贯穿整个系统**：
  - 上下文层：`AgentContext` 对人（直观的 `persist` + 可直接编辑的 `list[TurnContext]`，`Prompt` 支持直接传字符串或按序排列文本、文件路径与技能名集合的列表）；`HarnessSerializer` / `HarnessContext` 对事（把各产品千奇百怪的原生协议、CLI 导入导出、NDJSON 流式格式拦在产品边界内部）。

---

### 1.2 五种互不混淆的本体范畴

沿着“对人 / 对事”与“时间性、资源所有权”两条轴线切开，系统里的所有核心对象都严格落入**五种本体范畴**。设计或评审任何新类时，先确定它属于哪一个范畴，就能立刻判定它的可变性、归属和消亡条件：

| 本体范畴 | 存在方式（它本质上是什么） | 项目中的具象 | 核心不变量 |
| --- | --- | --- | --- |
| **① 静态蓝图（Blueprint）** | 面向人的构造声明，内存编辑无外部副作用 | `AgentConfigBuilder` 及其子 Builder、`~/.agents/agentrig/config.json` | 蓝图不创建或管理运行资源。可持久化配置与仅在内存中传递的工具声明共享一个配置入口。 |
| **② 受限运行实存（Bounded Live Config）** | 踏入运行世界后的**配置与运行时场地服务提供方**；可准备运行期资源并有受控状态变化，但骨架与边界在构建瞬间定死 | `AgentConfig` 独占 `EnvConfig`、`HarnessConfig`、`ProviderConfig`、`CliToolConfig` 与蓝图快照 `builder` | 只负责“配置”这一职能，拥有完整的配置数据、场地资源和方法。四个子 `Config` 在 `build()` 事务中收口算清路径长度、环境注入、白名单合并、专属目录物化与兼容性校验并冻结；静态文件后续变更不影响本次运行。 |
 | **③ 行动主体与共生设施（Subject & Isomorphic Runtime）** | 消费 `cfg` 场地服务的轻量调度 Facade（`Agent`），以及三套本体同构的活体执行设施 | `Agent` 构造、独占持有并跨轮调度 `harness`（`Harness`）、`exe`（`Execution`）与 `clits`（`CliTool`） | 繁琐的运行时配置逻辑与目录场地（含 `EnvConfig` 工作区／专属缓存与 `CliToolConfig` Socket 目录）全部下沉在 `Config` 体系内部，`Agent` 保持纯粹轻量的调度 Facade，单向依赖 `cfg`（避免 `Config ↔ 活执行组件` 循环引用）。工具实例随 Agent 存续，IPC 服务按轮起停，关闭时先停服务再经 `cfg.close()` 回收空 Socket 目录与环境资源。 |
| **④ 独立记录与事实载体（Independent Record）** | 脱离执行主体而独立存续的对话与结果 | `AgentContext`、`AgentResult`、`AgentEvent`、`CliToolResult`、`ExecutionResult` | 记录交付后由调用方持有，不随 `Agent` 消亡。可变性由记录自身的用途决定；不留影子副本。 |
| **⑤ 无状态边界媒介（Stateless Mediator）** | 只存在于两种本体交界处的构造器或翻译器；本身不占有跨周期状态 | `HarnessFactory`（①→③/⑤）、`HarnessSerializer`（④↔产品上下文） | 无跨调用运行状态、无需生命周期关闭；只做忠实映射与 fail-closed，不滞留两侧状态 |

这套范畴划分直接给出两条刚性的生命周期判据：

1. **配置场地与活体设施的分工，以及同构生命周期**（范畴 ② 与 ③ 的关系）：
   `AgentConfig` 是彻底的**配置与运行时场地服务提供方**——只负责“配置”这一职能，无论是配置数据、动态环境变量还是工作区与专属缓存场地，想到“配置”二字唯一要找的就是 `Config`。四个子 `Config`（`EnvConfig`、`HarnessConfig`、`ProviderConfig`、`CliToolConfig`）在 `AgentConfigBuilder.build()` 事务中把路径长度计算、客户端环境注入、沙箱白名单合并、专属目录与工作区物化及静态兼容性校验一次性算清并冻结。
   正因配置脏活全部下沉到 `Config` 体系内部，`Agent` 在同时持有 `harness`（`Harness`）、`exe`（`Execution`）与 `clits`（`CliTool`）三套本体同构的活体执行组件时，依然是一个**纯粹轻量的调度 Facade**：构造期只需 `self.cfg = builder.build()` 并据此拉起三个消费 `self.cfg` 的活组件，运行期协调锁、按轮起停与事件终态，关闭期按依赖逆序回收，且保持 `活执行组件 → AgentConfig` 的单向依赖，绝不产生 `Config ↔ 活组件` 的双向循环引用。
   以执行环境为例：Linux 下 `bwrap` 每次执行命令都会起一个短命子进程，跑完即销毁，但这只是**操作系统层面的实现策略**；对使用者而言，一个存活的 `Agent` 必须拥有连贯的、可跨 `run` 维护动态环境变量的配置场地（由 `agent.cfg.env` 统一提供服务），以及随主体常驻的无配置进程门面 `agent.exe`（负责流式管道、取消与回收），这是**产品体验层面的本体连续性**。不能因为 `bwrap` 不常驻，就把 `Execution` 削成按单次 `run` 反复新建销毁的临时对象，也不能让 `Execution` 私藏一份平行于 `EnvConfig` 的环境变量副本。

   `CliTool` 的类型和业务参数可以复用，服务实例由各自的 Agent 创建。两个 Agent 可以从同一蓝图构造，向同一个业务队列提交结果，却各自持有独立的工具状态、线程和 Socket。关闭其中一个只回收自己的服务，队列仍归调用方。这个归属在构造时就已确定，无须登记或争抢共享实例。

2. **组合限定所有权，不限制外部引用。** 一个组成部分同时只能属于一个整体，聚合则允许多个整体共享同一部分。每条交互记录归一个会话所有；事件、结果和调用方可以引用原记录。`fork()` 为分支复制记录。
   - `AgentContext` 属于范畴 ④（归调用方通过 `AgentContext()` 直接创建并所有），与 `Agent` 只是依赖与运行期临时借用关系，`Agent.close()` 绝不删除或作废上下文及其磁盘文件；目录存取直接归 `AgentContext` 自身提供。省略目录时直接读取 `EnvConfigBuilder.HOME_CONTEXTS`，不实例化 Builder、不保存目录状态；显式目录仍可覆盖。
   - `HarnessFactory` 属于范畴 ⑤（构造期媒介），完成校验与产品族创建后即退场，既不写入 `AgentConfig`，也不挂在 `Agent` 上。
   - 每个 `Harness` 独占自己的 `HarnessSerializer`。翻译器无状态，不持有文件句柄或连接，无需单独关闭。

---

### 1.3 从本体论导出的三条工程底线

立起上述五个范畴后，项目里其余核心原则都成为必然推论：

#### 1. 唯一真相，零平行状态（拒绝伪本体）
一个事实在系统里只能有一份真相源；在别处造出第二份影子状态或缓存，必然引发失步与补丁循环。
- **运行配置只认 `AgentConfig`**：`Agent`、`Harness`、`Execution`、`CliTool` 全部单向通过同一份 `cfg` 消费配置与场地服务，连运行期动态环境变量也统一归口 `cfg.env`（`getEnv()` / `setEnv` / `updateEnv` / `unsetEnv`），`Execution` 不持有任何配置状态，谁也不越级私藏 `EnvConfig`、`ProviderConfig` 或 `ModelSpec`。
- **上下文所见即所得**：Harness 用同一 `AgentContext` 读入历史、写回已核验的增量。首条有效输出确认本轮交互，输入随之保留。没有输出时不留下孤立的 Prompt；已有推理或工具交互时，即使最终没有回答也保留这段历史。分支、备份或重试由调用方决定。
- **谁产生事实，谁写入同一记录**：迟到的读者也要知道一次更新来自哪个会话、对应哪条记录。`AgentEvent` 把这三件事一起交付，直接引用历史对象。`getTurns()` 从事件筛选，无需并行维护另一份轮次列表。CLI 服务线程直接累积本轮 `CliToolResult`，`stop` 等线程退出后裁定并交付原对象。见[统一执行状态](AGENT.md#31a-统一执行状态)。
- **取消缓存型伪本体（`ModelConfig` / `models.json` 的教训）**：远端网关此刻提供哪些模型，是外部世界瞬时的经验事实，既不属于本地静态蓝图（①），也不属于受控运行实存（②）。把它落盘成带 `stale` / `discoveredAt` / `sourceRevision` 的缓存文件，等于凭空造了一个永远可能与现实脱节的伪本体。把模型查询前移为构建前的静态操作，选定后把完整 `ModelSpec` 固定进 `AgentConfig`，运行期按网关实际响应成败处理。
- **临时资源按实例隔离**：`HOME_CACHE`／`cfg.env.home_cache` 可承载加速提示、产品临时材料和 CLI 的 Socket 目录，不参与配置裁决。`HOME_CACHE/clits/` 下每个挂载工具的 Agent 独占一个子目录，回收服务后再删除。沙箱按实例精确授权子目录，不共享根目录的读写权限。
- **调用方进度不进入执行状态**：AgentRig 记录调用和上下文，不替调用方保存或推进应用进度。

#### 2. 诚实的边界：程序掌确定性，模型掌语义判断
不替调用方撒谎，不替底层掩盖限制，绝不把确定性契约寄托在概率性组件或隐式魔法上。
- **认知分工**：模型承担理解、归纳与语义生成；程序承担类型、格式、资源授权、生命周期与协议终态等确定性约束。底层 OS 进程退出码为 0 不能等同于会话正常完成，具体 Harness 必须核验产品真实终态。
- **路径与隔离诚实**：公共路径入口只接受 `str | Path` 原样转为 `Path`，不做隐式 `expanduser`、`resolve`、`abspath` 或 `base` 拼接；沙箱**只做原路径白名单隔离，不做 source→target 虚拟映射**，不建隐藏目录；`sandbox` 不可用直接失败，不静默退回 `host`。非交互运行不等待人类审批：OpenCode 默认导入将 `ask` 转为 `allow`、保留显式拒绝，并禁用 `question`；调用方直接提供的未转换 `ask` 在 `validate()` 拒绝，产品策略转换不改变执行环境的路径边界。
- **能力与故障诚实（Fail-Closed）**：`tokenUsage` 无法可靠纳入产品内置提示或原生历史时坦诚返回 `None`，不用粗略估算冒充真实值；产品无法把 `model.effort` 真实透传给模型请求时在 `validate()` 明确拒绝，绝不用空配置静默空转；产品无法无损表达某段 `TurnContext` 序列或遇到`Prompt.content` 中未登记的技能 时由 `Serializer` 当场报错，不静默删改；`Agent.close()` 释放失败时绝不提前置 `_closed = True` 粉饰太平，而是保留剩余句柄进入可重试的 `CLOSING`；单文件原子替换只承诺单文件，不夸大成跨文件事务。
- **对调用方保持事实边界**：AgentRig 只承诺公开执行契约，不把调用方目标或进度伪装成执行状态，也不用包装、底层捷径或伪造的中间态遮蔽实际执行结果。

#### 3. 语义显式建模，而非容器编程
前期调研 OpenCode、Claude Code、pi、Hermes 表明，不同产品在常驻指导、技能发现、推理暴露与工具协议上差异巨大。既不能把单一产品的内部协议硬当成通用标准，也不能为了追求“通用”造出过度间接的万能容器（如旧版 `AgentContext` 的 `BodyManager` + `Entry(section, role)` + `TurnView` + 跨产品 `Serialized`——人难用，落盘序列化又压扁丢失了推理与工具结构）。

**让类型直接说出领域语义**：`PersistContext` 表达基础指导、追加材料、工具声明与技能来源。声明不授权，引用不证明加载。`list[TurnContext]` 表达 `Prompt`、`File`、`FileType`、`Reasoning`、`Answer`、`Compaction` 与完整 `ToolCall`。父代理只记录委派和回执；子会话独立存在，由结果索引。产品特有声明和交互分别由 `CustomToolDesc` 和 `CustomToolCall` 保留。

**通用值规则归值的处理者**：声明工具不需要先理解一次工具调用。`Json.validate` 负责判断 JSON 值是否合法，`Json.copy` 在需要交付独立值时复制嵌套容器。工具声明接收外部参数、向外导出字典时需要隔离可变数据；观察本轮记录时需要看到同一对象。是否复制取决于这两种不同的使用目的。

落在 Python 编码上，对象必须同时拥有状态和行为：拒绝无归属的模块级函数，拒绝 god module，拒绝用裸 `dataclass` 当数据袋子逃避领域建模。

---

## 二、设计模式体系

设计模式在这里不是教科书套用，而是**守卫上述五种本体范畴边界的结构语汇**。每个选用的模式，都明确对应某一对范畴之间的转换或隔离。

### 2.1 抽象工厂（Abstract Factory）+ 显式导出发现

- **守卫的边界**：范畴 ⑤（`HarnessFactory`）将范畴 ①（静态蓝图）原子转换为共生的范畴 ③（`Harness`）与范畴 ⑤（无状态 `HarnessSerializer` / `HarnessContext`）。
- **解决的张力**：OpenCode 与 Native 的差异不是单个算法函数，而是执行协议、上下文双向投影与私有上下文结构必须成套匹配的产品族。
- **结构落点**：`HarnessFactory` 收拢构造期的静态契约：
  - `name$`（产品匹配键）
  - `canCfgBuilderWorks(builder)$`（构建事务中的产品核实；docstring 即权威配置说明书，缺项报错列出字段名但不泄露值，可执行产品契约允许的有界探测）
  - `setCfgBuilderOptions(cfg_builder, default=False)$`（直接配置调用方的 Builder。选择时只补齐非交互选项；导入本机配置时由工厂先读完并校验，再写选项、模型及供应商）
  - `getProvidedModelList()$`（产品或安装配置自有模型）
  - `getRequiredPaths(env_vals, home_cache)$` 声明外部路径及写权限，`getOwnedPaths(env_vals, home_cache)$` 声明专属目录。授权不意味着接管文件，构建器创建的目录由 `EnvConfig` 回收。
  - `getHarness(config)$`（原子创建匹配的 `Harness` 与无状态 `HarnessSerializer`）
- **显式导出发现**：`AgentConfigBuilder.build()` 不查硬编码映射表，也不扫描私有子模块，而是直接检查 `agentrig.harness.__all__` 中明确导出的 `HarnessFactory` 具体子类并按 `name` 精确匹配，缺失或重名直接失败。
- **红线**：`HarnessConfig` 只存 `(name, options, auto_compact, allow_commands, allow_web, allow_subagents)` 纯值；Factory 不写入 `AgentConfig`，也不由 `Agent` 长期持有。

---

### 2.2 统一流式构建器 + 蓝图快照派生（Uniform Fluent Builder & Blueprint Snapshot）

- **守卫的边界**：范畴 ①（`AgentConfigBuilder` 族）与范畴 ②（`AgentConfig`）之间的转换与再派生。
- **解决的张力**：同时兑现“对人（静态清晰、随便拼、高级覆盖低级、管文件发版）”与“对事（`build()` 瞬间锁定边界、管理真实资源）”。
- **ConfigBuilder 统一规范**：根 `AgentConfigBuilder` 聚合 `env`、`harness`、`provider`、`clits` 四个子 Builder。前三个子 Builder 的配置项采用同名 callable（无参读取、传参写入并返回根 Builder）和私有存储。`clits` 按名称管理一组装配声明：
  - `EnvConfigBuilder.HOME` / `HOME_CONTEXTS` / `HOME_CACHE`（公开类常量，统一决定构建和默认持久化目录）
  - `env.workspace(value)` / `env.paths(value)` / `env.env_vals(value)` / `env.mode(value)` ↔ `-_workspace` / `-_paths` / `-_env_vals` / `-_mode`
  - `provider.provider(value)` / `provider.model(value)` ↔ `-_provider` / `-_model`
  - `clits.add(tool_type, *args, **kwargs)`、`remove(name)`、`clear()` 编辑 `_tools` 并返回根 Builder，`tools()` 读取声明，`validate()` 校验声明与命令权限，无参 `build()` 创建独占 Socket 目录并产出与 `EnvConfig` 同构的 `CliToolConfig`。具体类由应用直接提供，`name` 用于判重和结果查询，不用于动态导入。
  - `harness.name(value, *, default=False)` / `harness.options(value)` ↔ `-_name` / `-_options`（`name` 通过 `resolveFactory` 当场解析唯一导出的工厂；`default(target)` 复用 `name` 导入本机配置；`options` 只按顶层键更新，不调用工厂）
- **构建瞬间定界**：产品、供应商、环境、CLI 工具四个子构建器对称提供 `validate()` 与无参 `build()`，各自校验并构造候选配置。根 `AgentConfigBuilder.build()` 在同一事务内先构建 `clits` 与 `env`，合并 `CliToolConfig` 的客户端环境增量与沙箱路径授权，完成跨对象综合校验，失败时回滚已创建的 `env` 与 `clits`，成功一次总装 `AgentConfig` 并克隆蓝图后才交付（交付后 `Agent` 不再改写 `cfg.env`）；host 跳过沙箱路径发现。`EnvConfig` 负责环境与产品专属目录资源，`CliToolConfig` 负责冻结计划与独占 Socket 目录的 `rmdir` 回收，`Agent` 只负责创建活工具及服务启停与回收。
- **蓝图快照再派生（`cfg.builder`）**：`build()` 克隆一份独立的 `AgentConfigBuilder` 挂在 `AgentConfig.builder` 上；运行态 `EnvConfig` 与 `ProviderConfig` 因此无需再为回溯蓝图而重复存储静态副本。需要派生新配置、换模型或换产品时，直接通过 `AgentConfigBuilder(cfg.builder)` 拷贝该快照即可，自然与活目录句柄、运行期动态环境变量及上一个产品的自动附加路径隔离。
- **内存装配与文件存取分开**：内存派生和 `cfg.builder` 快照复制工具声明的容器，保留类与业务参数引用。`AgentConfigBuilder.default()` 先导入所选 Harness 的本机默认配置，再应用全局文件保存的选项、provider 和 model；`getProviderList()` 只读取全局供应商列表。`save(path)` / `load(path)` 存取独立文件中的 `env`、`harness`、`provider_config` 和 `model`，不重新导入产品默认值。两种文件都不处理 `clits`。
- **无状态探测**：类上调用 `ProviderConfigBuilder.getProvidedModelList(spec)` 与 `ProviderConfigBuilder.validate(spec, model=None)` 直接接收已校验的 `ProviderSpec`。实例上的无参 `validate()` 只校验本地选择，不访问网关。
- **探测服从执行边界**：host 配置阶段可以执行有界产品探测；sandbox Builder 不在构建期直接启动产品进程，无法静态确认的版本与产品目录信息延后到 `Execution` 隔离内核实，或由调用方显式提供，不能用“清空环境变量”冒充文件系统隔离。

---

### 2.3 模板方法（Template Method）+ 无状态双向适配器（Adapter）

- **守卫的边界**：范畴 ③（`Harness`）调度范畴 ⑤（`HarnessSerializer`）完成范畴 ④（`AgentContext`）与产品私有上下文的双向投影及响应译出。
- **解决的张力**：OpenCode（`import` → `run --format json` → `export` CLI）与 Native（`python -I transport.py` + `run_command` 循环）执行机制迥异，但外部同步、流式与异步运行契约必须一致。
- **结构落点**：
  - `CliTool` 基类先建立 `cfg` 和服务字段，再调用子类的 `hookInit(*args, **kwargs)`，最后校验 `schema()`。这样业务初始化可以直接使用实际工作区，校验规则也能引用已初始化的业务状态。每轮 `start()` 只启动服务，不重复初始化业务状态。
  - Agent 调用 `harness(execution, actx, result)`。基类 `__call__` 管理设施、投影输入、交付记录并核验返回状态。同一对象的 `run(execution, hctx, emit)` 只处理产品协议。两个签名分别向框架和产品作者说明各自需要什么。
  - **产品知道何时有新内容，框架知道谁在等它。** Native 能逐次提交模型回复，OpenCode 要等导出后才能分清回答和压缩摘要。产品每次调用 `emit`，基类就让 Serializer 合入这段内容，再通知读者。若把写回和通知分给产品作者做两次，一次遗漏就会让下一轮读到调用方没看见的回答。

---

### 2.4 收集参数（Collecting Parameter）：共享单轮记录

- **会话可以延续，调用各有结果。** `Agent` 和 `Harness.__call__` 共享一份 `AgentResult`。同一个子会话可以多次工作，`session_id` 关联历史，父会话中每条 `SubagentToolCall` 的 `call_id` 标识一次调用。`Harness` 直接根据回执通知读者。事件时间记录交付时刻，先后以追加顺序为准。只有 Agent 知道本轮资源何时收完，因而由它发布主终态。
- **等待属于结果，取消属于 Agent**。`arun` 启动一轮，`run` 再等这份结果的 `join()`。读者可以各自等、各自读；中断一个读者不应取消其他人正在观察的任务。结果不必持有线程，也无需为等待消耗一遍历史。
- `CliTool.start` 创建并返回本轮结果，服务线程直接累积答案，幂等的 `stop` 返回同一对象。`stop(cancel=True)` 只发信号，跳过未进入的回调，在途回调完成后退出。清理重试可消除已解决的清理错误，保留提交拒收等历史事实。

---

### 2.5 常驻执行门面（Resident Execution Facade）— `Execution` & `ExecutionResult`

- **守卫的边界**：范畴 ③ 的常驻行动肢体（`agent.exe`），向上兑现连贯的进程控制与流式管道能力，向下封装离散的 OS 子进程与 `bwrap` 隔离细节，且严格不持有配置状态。
- **结构落点**：`Exec` 层收口为与 `Agent` 生命周期同构的 `Execution(cfg)` 和不可变值对象 `ExecutionResult`：
  - 不持有任何环境变量或路径副本，每次 `execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 实时读取 `cfg.env.workspace`、`cfg.env.paths` 与 `cfg.env.getEnv()`，并支持单条命令局部 `env` 覆盖（如 OpenCode 含 `apiKey` 的 `OPENCODE_CONFIG_CONTENT`）与边读管道边回调；
  - `cancel()` 终止当前活动进程组并置位取消标记，扩展 Harness 通过 `cancellationRequested()`／`waitForCancellation(timeout=None)` 协作结束自身阻塞；每次新调用开始前由 `resetCancellation()` 复位，`Agent.close()` 时统一回收。

---

### 2.6 规范化入口与一类两用值对象

- **`Prompt.fromInput(value)`**：`Agent.run` 和 `arun` 统一接收 `Prompt`、字符串或按序排列的文本、路径和技能集合列表。`File` 只引用调用方保管的普通文件；发送时取当前内容，历史只保存路径。工具结果属于原调用。
- **`ModelSpec` 一类两用**：同一个 7 字段不可变值对象，发现阶段以 `effort=None` 描述模型能力，调用 `selectEffort(effort)` 后成为选定配置，并自带 `format()` / `toJson()` / `fromJson()`，彻底替代分散的 `ModelEntry`、selector 字符串与 `Harness.formatModel`。

---

### 2.7 刻意拒绝的模式（基于本体错位的反模式清单）

拒绝什么，往往比选用什么更能定义一套架构的边界：

| 刻意拒绝的模式 | 造成的本体错位 | 本项目的替代方案 |
| --- | --- | --- |
| **全局注册表 / Service Locator**（`HarnessProducts` / `implementations` 注入） | 把静态发现中心化并硬编码，将执行类型泄漏到下游配置与应用层 | `agentrig.harness.__all__` 显式导出 + `Factory.name` 精确解析 |
| **运行期发现 + 磁盘缓存失效机**（`ModelConfig` / `models.json`） | 捏造了一个既非静态蓝图又无法保证符合外部现实的**伪本体** | 构建前静态直查（`ProviderConfigBuilder` / `HarnessFactory`），构造期固定 `ModelSpec` |
| **平行状态词汇或结果字段** | 将记录混入运行设施，或在不同位置重复表达同一事实 | 公用 `Status` 与各自合法子集；`AgentEvent` 直接引用 `TurnContext`；设施生命周期保留 `HarnessState` |
| **万能通用容器与编辑 DSL**（`BodyManager` / `Entry` / `TurnView` / 跨产品 `Serialized`） | 用泛化容器抹平领域语义，对人难用、对事又压扁丢信息 | 显式 `PersistContext` + 普通 `list[TurnContext]` + 每产品双向 `HarnessSerializer` |
| **无归属模块级函数、God Module、裸 `dataclass` 数据袋** | 瓦解对象边界，使状态、行为与 UML 类图彻底脱节 | 行为归属明确对象；`dataclass` 仅用于维护自身不变量的不可变值对象 |

---

## 三、用这套框架做设计与审查

1. **UML 先行，先定范畴再写代码**。
   任何新增类、字段、公开方法或跨模块依赖，必须先落入 `docs/mmds/*.mmd`，并能明确回答：它面向人还是面向事？属于五种本体范畴中的哪一种？谁创建它、谁拥有它、谁能改它、它何时消失？答不清楚就退回建模，绝不打补丁。
2. **用“生产调用方第一视角”做试金石**。
   不要只看单类 API 是否美观，而是站在真实调用方从零写下最小伪代码，按所审接口覆盖连续调用、取消与失败后的处理、上下文复用或接入新产品，沿着同一份数据追问每一次转换到底新增了什么信息或责任。如果某一步只是因为现有 API 逼着你“先造实存再退回蓝图”或“绕道传参”，那一定是本体划界出了错。
3. **“设计成立”与“实现符合文档”双线独立审查**。
   文档、UML、代码与测试完全可以一起忠实地重复同一个错误。符合性审查回答“代码有没有兑现书面契约”，设计审查回答“假设代码一字不差兑现了文档，这套本体划分和模式选择本身立不立得住”——两者各司其职，绝不互相抵消。
