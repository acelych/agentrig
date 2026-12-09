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
- **`ConfigBuilder` 面向的是“人”（调用方、配置维护者）**。它不对混乱的底层实现负责，不创建临时目录，不起进程，不持锁，只存在于无副作用的符号域中。正因为面对的是人，它自身的字段结构必须是**纯静态、规整、一眼可理解的**——可配置实例字段使用同名 callable；进程级目录基线由 `EnvConfigBuilder.HOME`／`HOME_CONTEXTS`／`HOME_CACHE` 三个公开类常量表达，不伪装成实例输入。也正因为它与现实世界的副作用隔着一道门，人才能放心地复制、拼接和覆盖实例配置。
- **`AgentConfig` 面向的是“事”（运行期、文件系统、沙箱、真实进程）**。跨过 `build()` 的那一刻，对象就真正进入了混乱、运动且充满偶然性的现实世界——要按需物化专属临时工作区、合并当前产品的必需白名单路径、承载资源占用与释放的真实生命周期。**正因为它身处混乱与运动之中，才必须在进入运行世界的那一瞬间把它的结构骨架和变化范围严严实实地约束起来**：它可以在运行期管理活资源，但它的可能性空间被永久封闭在当初那套 `ConfigBuilder` 的字段组合之内，绝不会在运行中凭空长出新字段、偷偷换模型或暗中扩大白名单。

把这一层本体关系立住，整条配置链的核心性质就全部自然推演出来了：

- **为什么 `AgentConfig` 直接携带 `builder` 快照**：就像活细胞体内携带自己的 DNA，每一个动态的 `AgentConfig` 在 `build()` 时克隆并公开保存一份独立的 `AgentConfigBuilder` 快照（`cfg.builder`）。静态蓝图输入（`workspace`、`paths`、`env_vals`、`mode`、完整多 `providers` 候选池与 `model`）唯一留在 `cfg.builder` 中；运行态的 `EnvConfig` 不再重复保存静态副本，只保留生效的 `workspace`、`owns_workspace`、`paths`、`owned_paths`、`mode` 与 `getEnv()` 等运行态；运行态 `ProviderConfig` 只保留本次生效的单个 `spec` 与 `model`。需要派生新配置、换模型或换产品时，直接经 `AgentConfigBuilder(cfg.builder)` 克隆一份新蓝图修改并重新构建，活资源句柄、运行期动态环境变量与上一个产品的自动附加路径自然隔离。
- **为什么静态文件读写绝不能经过动态 `Config`**：读写静态蓝图文件（`save(path)` / `load(path)`）或加载全局默认配置（`default()` / `getProviderList()`）是“人与静态蓝图”的交互，和启动一个活 Agent 无关。项目早期曾让 `AgentConfig` 兼任文件编解码（原 OpenLibr 历史基线 `f165504`），导致还没有任何 Agent 时，调用方却必须先构造出一个运行时 `AgentConfig` 再退回静态输入——这是典型的范畴倒置。
- **这条二分横向贯穿整个系统**：
  - 上下文层：`AgentContext` 对人（直观的 `persist` + 可直接编辑的 `list[TurnContext]`，`Prompt` 支持直接传字符串、`(文本, 文件列表)` 或 `(文本, 文件列表, 技能名列表)`）；`HarnessSerializer` / `HarnessContext` 对事（把各产品千奇百怪的原生协议、CLI 导入导出、NDJSON 流式格式拦在产品边界内部）。

---

### 1.2 五种互不混淆的本体范畴

沿着“对人 / 对事”与“时间性、资源所有权”两条轴线切开，系统里的所有核心对象都严格落入**五种本体范畴**。设计或评审任何新类时，先确定它属于哪一个范畴，就能立刻判定它的可变性、归属和消亡条件：

| 本体范畴 | 存在方式（它本质上是什么） | 项目中的具象 | 核心不变量 |
| --- | --- | --- | --- |
| **① 静态蓝图（Blueprint）** | 面向人的纯符号构造态；结构静态清晰、操作自由无副作用 | `AgentConfigBuilder` 及其子 Builder、`~/.agents/agentrig/config.json` | 绝不持活资源句柄；实例输入使用同名 callable + 私有存储，目录基线使用公开类常量；单向经 `build()` 跨越到运行实存 |
| **② 受限运行实存（Bounded Live Config）** | 踏入运行世界后的资源所有者；承载真实资源，但骨架与边界在构建瞬间定死 | `AgentConfig`（聚合 `EnvConfig` / `HarnessConfig` / `ProviderConfig`，并携带蓝图快照 `builder`） | 唯一运行配置管理者；`EnvConfig` 只存生效运行态，`ProviderConfig` 只存生效单 `spec` 与 `model`，静态蓝图与多 provider 候选池统一保留在 `cfg.builder` 快照中；不受后续静态文件变更追改 |
| **③ 行动主体与共生设施（Subject & Isomorphic Runtime）** | 在时间中持续行动的主体及其不可分割的执行肢体 | `Agent` + `Harness` + `Execution`（`agent.exe`）+ 可选 `CliTool` | 三者生命周期严格同构（同生共死，支持 `with` 上下文管理）；`CliTool` 含运行期回调与 IPC 子线程，仅在构造 `Agent` 时挂载而不进入静态 `ConfigBuilder`；**主体的连续产品体验优先于底层机制的离散实现** |
| **④ 独立记录与事实载体（Independent Record）** | 脱离单次执行主体而独立存续的对话与运行结果 | `AgentContext`、`AgentResult`（`AgentResultStatus`、`CliToolResult`） | 归属调用方，**不随 `Agent` 消亡**；追求绝对保真，不留影子副本 |
| **⑤ 无状态边界媒介（Stateless Mediator）** | 只存在于两种本体交界处的构造器或翻译器；本身不占有跨周期状态 | `HarnessFactory`（①→③/⑤）、`HarnessSerializer`（④↔产品上下文） | 无跨调用运行状态、无需生命周期关闭；只做忠实映射与 fail-closed，不滞留两侧状态 |

这套范畴划分直接给出两条刚性的生命周期判据：

1. **同构生命周期，且“实现策略 ≠ 产品体验”**（范畴 ③ 内部）：
   `Agent`、`AgentConfig`、`Harness` 与 `Execution`（`agent.exe`）共同构成一个存活的工作主体，在 `Agent(builder)` 时一同拉起，在 `Agent.close()`（或 `with` 退出）时一同回收。
   以执行环境为例：Linux 下 `bwrap` 每次执行命令都会起一个短命子进程，跑完即销毁，但这只是**操作系统层面的实现策略**；对使用者而言，一个存活的 `Agent` 必须拥有连贯的、可跨 `run` 维护动态环境变量的执行环境（由 `agent.cfg.env` 统一维护），以及随主体常驻的无配置进程门面 `agent.exe`（负责流式管道、取消与回收），这是**产品体验层面的本体连续性**。不能因为 `bwrap` 不常驻，就把 `Execution` 削成按单次 `run` 反复新建销毁的临时对象，也不能让 `Execution` 私藏一份平行于 `EnvConfig` 的环境变量副本。

2. **跨范畴对象坚决不硬绑组合关系**：
   - `AgentContext` 属于范畴 ④（归调用方通过 `AgentContext()` 直接创建并所有），与 `Agent` 只是依赖与运行期临时借用关系，`Agent.close()` 绝不删除或作废上下文及其磁盘文件；目录存取直接归 `AgentContext` 自身提供。省略目录时直接读取 `EnvConfigBuilder.HOME_CONTEXTS`，不实例化 Builder、不保存目录状态；显式目录仍可覆盖。
   - `HarnessFactory` 属于范畴 ⑤（构造期媒介），完成校验与产品族创建后即退场，既不写入 `AgentConfig`，也不挂在 `Agent` 上。
   - `HarnessSerializer` 同样属于范畴 ⑤（无状态双向翻译器），不持有文件句柄或连接，因此不存在“关闭 Serializer”这种伪生命周期。

---

### 1.3 从本体论导出的三条工程底线

立起上述五个范畴后，项目里其余核心原则都成为必然推论：

#### 1. 唯一真相，零平行状态（拒绝伪本体）
一个事实在系统里只能有一份真相源；在别处造出第二份影子状态或缓存，必然引发失步与补丁循环。
- **运行配置只认 `AgentConfig`**：`Agent`、`Harness`、`Execution` 全部通过同一份 `cfg` 访问配置，连运行期动态环境变量也统一归口 `cfg.env`（`getEnv()` / `setEnv` / `updateEnv` / `unsetEnv`），`Execution` 不持有任何配置状态，谁也不越级私藏 `EnvConfig`、`ProviderConfig` 或 `ModelSpec`。
- **单次运行结果只认一份 `AgentResult`，流式观测直出 `TurnContext`**：`Agent.run` / `stream` / `arun` / `astream` 一开头创建唯一的 `AgentResult`（状态为闭合枚举 `AgentResultStatus`，取消空壳 `error_kind`）传给 `Harness.run` 与 `_run` 就地写入，彻底消除过去 `Harness` 自持 `_status/_text/_error` 再拷贝构造结果的平行状态；流式观测直接借由 `HarnessSerializer.deserialize(source) -> list[TurnContext]` 以 Turn 完成级实时产出 `TurnContext` 并在末尾交付权威 `AgentResult`，产品可增量消费长生命周期原生上下文，也可翻译一次性响应投影，拒绝引入平行于 `TurnContext` 的第二套 `AgentEvent` 体系。`Harness` 只保留自身的生命周期状态 `HarnessState`（`READY / RUNNING / CLOSING / CLOSED / FAULTED`）。
- **取消缓存型伪本体（`ModelConfig` / `models.json` 的教训）**：远端网关此刻提供哪些模型，是外部世界瞬时的经验事实，既不属于本地静态蓝图（①），也不属于受控运行实存（②）。把它落盘成带 `stale` / `discoveredAt` / `sourceRevision` 的缓存文件，等于凭空造了一个永远可能与现实脱节的伪本体。把模型查询前移为构建前的静态操作，选定后把完整 `ModelSpec` 固定进 `AgentConfig`，运行期按网关实际响应成败处理。`HOME_CACHE`／`cfg.env.home_cache` 只承载可重建的加速提示或产品临时材料；删除内容不改变配置裁决，产品在运行前重建所需目录，运行后尽力清理本次临时材料。沙箱中的产品临时材料按 Agent 使用不同的精确授权目录，不能让一个产品根目录成为多个 Agent 互相可读写的共享授权。
- **调用方进度不进入执行状态**：AgentRig 记录调用和上下文，不替调用方保存或推进应用进度。

#### 2. 诚实的边界：程序掌确定性，模型掌语义判断
不替调用方撒谎，不替底层掩盖限制，绝不把确定性契约寄托在概率性组件或隐式魔法上。
- **认知分工**：模型承担理解、归纳与语义生成；程序承担类型、格式、资源授权、生命周期与协议终态等确定性约束。底层 OS 进程退出码为 0 不能等同于会话正常完成，具体 Harness 必须核验产品真实终态。
- **路径与隔离诚实**：公共路径入口只接受 `str | Path` 原样转为 `Path`，不做隐式 `expanduser`、`resolve`、`abspath` 或 `base` 拼接；沙箱**只做原路径白名单隔离，不做 source→target 虚拟映射**，不建隐藏目录；`sandbox` 不可用直接失败，不静默退回 `host`；非交互运行包统一在 `validate()` 拒绝 `"ask"`，绝不静默继承宿主交互式 `"ask"`，也不默认全放开 `"allow"`。
- **能力与故障诚实（Fail-Closed）**：`tokenUsage` 无法可靠纳入产品内置提示或原生历史时坦诚返回 `None`，不用粗略估算冒充真实值；产品无法把 `model.effort` 真实透传给模型请求时在 `validate()` 明确拒绝，绝不用空配置静默空转；产品无法无损表达某段 `TurnContext` 序列或遇到未注册 `Prompt.skills` 时由 `Serializer` 当场报错，不静默删改；`Agent.close()` 释放失败时绝不提前置 `_closed = True` 粉饰太平，而是保留剩余句柄进入可重试的 `CLOSING`；单文件原子替换只承诺单文件，不夸大成跨文件事务。
- **对调用方保持事实边界**：AgentRig 只承诺公开执行契约，不把调用方目标或进度伪装成执行状态，也不用包装、底层捷径或伪造的中间态遮蔽实际执行结果。

#### 3. 语义显式建模，而非容器编程
前期调研 OpenCode、Claude Code、pi、Hermes 表明，不同产品在常驻指导、技能发现、推理暴露与工具协议上差异巨大。既不能把单一产品的内部协议硬当成通用标准，也不能为了追求“通用”造出过度间接的万能容器（如旧版 `AgentContext` 的 `BodyManager` + `Entry(section, role)` + `TurnView` + 跨产品 `Serialized`——人难用，落盘序列化又压扁丢失了推理与工具结构）。

正确做法是**让类型直接说出领域语义**：`PersistContext(SystemContext, ProjectContext)` 表达常驻区，普通 `list[TurnContext]` 表达有序对话流，子类精确对应 `Prompt`（含 `files` 与 `skills`）、`Reasoning`、`Answer` 与完整成对的 `ToolCall`（8 个高频标准子类 `Read` / `Write` / `Edit` / `Grep` / `Glob` / `Bash` / `WebFetch` / `Subagent` + 按 `harness_name` 兜底的 `CustomToolCall`）；产品差异完整留给各自的 `HarnessSerializer` 双向无损投影。

落在 Python 编码上，对象必须同时拥有状态和行为：拒绝无归属的模块级函数，拒绝 god module，拒绝用裸 `dataclass` 当数据袋子逃避领域建模。

---

## 二、设计模式体系

设计模式在这里不是教科书套用，而是**守卫上述五种本体范畴边界的结构语汇**。每个选用的模式，都明确对应某一对范畴之间的转换或隔离。

### 2.1 抽象工厂（Abstract Factory）+ 显式导出发现

- **守卫的边界**：范畴 ⑤（`HarnessFactory`）将范畴 ①（静态蓝图）原子转换为共生的范畴 ③（`Harness`）与范畴 ⑤（无状态 `HarnessSerializer` / `HarnessContext`）。
- **解决的张力**：OpenCode 与 Native 的差异不是单个算法函数，而是执行协议、上下文双向投影与私有上下文结构必须成套匹配的产品族。
- **结构落点**：`HarnessFactory` 收拢构造期全部 7 项静态契约：
  - `name$`（产品匹配键）
  - `validate(builder)$`（完整静态核实；docstring 即权威配置说明书，缺项报错列出字段名但不泄露值）
  - `default(builder)$`（显式读取该产品在本机安装的真实默认配置并同步自身 name；HarnessConfigBuilder 在候选 Builder 上执行，遵循统一覆盖语义，允许覆盖 name/options/model/provider、禁止改写 env，仅在成功后一次性提交，确保所见即所得且失败或越权修改不污染原配置）
  - `getProvidedModelList()$`（产品或安装配置自有模型）
  - `getHarnessOptions()$`（是否支持下游命令工具及所需选项）
  - `getRequiredPaths(env_vals, home_cache)$`（sandbox 产品以不可变 `RequiredPath(path, writable, owned)` 声明运行所需的原路径白名单；`owned=True` 显式表示由 `EnvConfig` 独占创建并在关闭时回收，显式环境与 Builder 派生 cache 是全部输入）
  - `createHarness(config)$`（原子创建匹配的 `Harness` 与无状态 `HarnessSerializer`）
- **显式导出发现**：`AgentConfigBuilder.build()` 不查硬编码映射表，也不扫描私有子模块，而是直接检查 `agentrig.harness.__all__` 中明确导出的 `HarnessFactory` 具体子类并按 `name` 精确匹配，缺失或重名直接失败。
- **红线**：`HarnessConfig` 只存 `(name, options)` 纯值；Factory 不写入 `AgentConfig`，也不由 `Agent` 长期持有。

---

### 2.2 统一流式构建器 + 蓝图快照派生（Uniform Fluent Builder & Blueprint Snapshot）

- **守卫的边界**：范畴 ①（`AgentConfigBuilder` 族）与范畴 ②（`AgentConfig`）之间的转换与再派生。
- **解决的张力**：同时兑现“对人（静态清晰、随便拼、高级覆盖低级、管文件发版）”与“对事（`build()` 瞬间锁定边界、管理真实资源）”。
- **ConfigBuilder 统一规范**：根 `AgentConfigBuilder` 仅聚合 `env`、`harness`、`provider` 三个子 Builder（与 `AgentConfig` 三块子配置严格对称），实例配置字段对应同名 callable（无参读取、传参写入并返回根 Builder）和私有存储。目录基线是受控例外，不属于蓝图输入：
  - `EnvConfigBuilder.HOME` / `HOME_CONTEXTS` / `HOME_CACHE`（公开类常量，统一决定构建和默认持久化目录）
  - `env.workspace(value)` / `env.paths(value)` / `env.env_vals(value)` / `env.mode(value)` ↔ `-_workspace` / `-_paths` / `-_env_vals` / `-_mode`
  - `provider.providers(value)` / `provider.model(value)` ↔ `-_providers` / `-_model`
  - `harness.name(value)` / `harness.options(value)` ↔ `-_name` / `-_options`（`name` 支持产品名或导出 Factory 类；`harness.default(target)` 通过候选 Builder 原子导入本机产品默认配置；`harness.resolveFactory(target)` 解析唯一导出 Factory）
- **构建瞬间定界**：子 Builder 不各自提供 `build()`；纯值校验、Factory 解析、`Factory.validate(builder)`、sandbox 下 `Factory.getRequiredPaths(env_vals, home_cache)` 的 `RequiredPath` 资源声明、owned 资源物化、授权合并、单 provider/model 收敛与蓝图快照克隆，全部在根 `AgentConfigBuilder.build()` 一次完成；host 不运行沙箱专用路径发现。
- **蓝图快照再派生（`cfg.builder`）**：`build()` 克隆一份独立的 `AgentConfigBuilder` 挂在 `AgentConfig.builder` 上；运行态 `EnvConfig` 与 `ProviderConfig` 因此无需再为回溯蓝图而重复存储静态副本。需要派生新配置、换模型或换产品时，直接通过 `AgentConfigBuilder(cfg.builder)` 拷贝该快照即可，自然与活目录句柄、运行期动态环境变量及上一个产品的自动附加路径隔离。
- **全局默认库与蓝图文件解耦**：`AgentConfigBuilder.default()` / `getProviderList()` 只从 `EnvConfigBuilder.HOME` 读取全局静态资源；而 `builder.save(path)` / `AgentConfigBuilder.load(path)` 面向任意指定文件路径，完整序列化与还原整棵 Builder 蓝图（`env` 只含 workspace／paths／env_vals／mode），互不缠绕。
- **无状态静态探测**：`ProviderConfigBuilder.getProvidedModelList(spec)` 与 `verified(spec, model=None)` 为静态方法，直接接收已校验的 `ProviderSpec` 值对象，无需拆包凭据，也无需已绑定或已保存的 Builder 实例即可测网关与拉候选。
- **探测服从执行边界**：host 配置阶段可以执行有界产品探测；sandbox Builder 不在构建期直接启动产品进程，无法静态确认的版本与产品目录信息延后到 `Execution` 隔离内核实，或由调用方显式提供，不能用“清空环境变量”冒充文件系统隔离。

---

### 2.3 模板方法（Template Method）+ 无状态双向适配器（Adapter）

- **守卫的边界**：范畴 ③（`Harness`）调度范畴 ⑤（`HarnessSerializer`）完成范畴 ④（`AgentContext`）与产品私有上下文的双向投影及响应译出。
- **解决的张力**：OpenCode（`import` → `run --format json` → `export` CLI）与 Native（`python -I transport.py` + `run_command` 循环）执行机制迥异，但外部同步、流式与异步运行契约必须一致。
- **结构落点**：
  - `Harness.run(execution, context, result, on_turn=None)` 作为模板方法，固定串联状态校验 → `serializer.serialize(context, cfg.env.workspace)` → 子类唯一的受保护钩子 `#_run(execution, productContext, result, on_turn=None)` → 终态收口。具体 Harness 在实际原生输出边界调用 `serializer.deserialize(source)`，不由基类假设所有产品 Context 都持有消费游标。
  - `HarnessSerializer` 是无状态双向适配器，`deserialize(source) -> list[TurnContext]` 直接译出 turn：OpenCodeContext 以已消费 part 标识支持增量调用，NativeContext 则是只含 OpenAI-compatible messages 的单次请求或响应投影。该合同统一同步 `run` 与流式 `stream`/`astream`（零平行事件类），也被 `Agent.tokenUsage()` 直接复用，确保“发送给模型的上下文”与“统计的 token 口径”严格一致。

---

### 2.4 收集参数（Collecting Parameter）— 共享 `AgentResult`

- **守卫的边界**：范畴 ④（单次运行记录 `AgentResult`）贯通范畴 ③（`Agent` → `Harness` → `#_run`），防止运行结果退化成范畴 ③ 的平行状态。
- **结构落点**：`Agent.run` / `stream` / `arun` / `astream` 创建唯一的 `AgentResult`（状态为闭合枚举 `AgentResultStatus`，无 `error_kind`）并传给 `Harness.run(execution, context, result, on_turn=...)`；整条调用链调用其公开方法（`markRunning`、`appendText`、`addArtifact`、`markSucceeded` / `markFailed(error)` / `markCancelled` / `markUnsupported(error)`）就地累加，最终由 `Agent` 写入 `setContextTurns(context_id, added_turn_ids)` 并返回／末尾产出。具体对话与工具失败明细留在 `AgentContext.turns` 中不重复拷贝。

---

### 2.5 常驻执行门面（Resident Execution Facade）— `Execution` & `ExecutionResult`

- **守卫的边界**：范畴 ③ 的常驻行动肢体（`agent.exe`），向上兑现连贯的进程控制与流式管道能力，向下封装离散的 OS 子进程与 `bwrap` 隔离细节，且严格不持有配置状态。
- **结构落点**：`Exec` 层收口为与 `Agent` 生命周期同构的 `Execution(cfg)` 和不可变值对象 `ExecutionResult`：
  - 不持有任何环境变量或路径副本，每次 `execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 实时读取 `cfg.env.workspace`、`cfg.env.paths` 与 `cfg.env.getEnv()`，并支持单条命令局部 `env` 覆盖（如 OpenCode 含 `apiKey` 的 `OPENCODE_CONFIG_CONTENT`）与边读管道边回调；
  - `cancel()` 终止当前活动进程组并置位取消标记，扩展 Harness 通过 `cancellationRequested()`／`waitForCancellation(timeout=None)` 协作结束自身阻塞；每次新调用开始前由 `resetCancellation()` 复位，`Agent.close()` 时统一回收。

---

### 2.6 规范化入口与一类两用值对象

- **`Prompt.fromInput(value)`**：`Agent.run` / `stream` / `arun` / `astream` 统一接收 `Prompt` 概念，同时兼容 `"message..."`、`("message...", [files])` 与 `("message...", [files], [skills])` 三种对人友好的简易构造，兼顾调用轻盈与结构严谨。
- **`ModelSpec` 一类两用**：同一个 7 字段不可变值对象，发现阶段以 `effort=None` 描述模型能力，调用 `selectEffort(effort)` 后成为选定配置，并自带 `format()` / `toJson()` / `fromJson()`，彻底替代分散的 `ModelEntry`、selector 字符串与 `Harness.formatModel`。

---

### 2.7 刻意拒绝的模式（基于本体错位的反模式清单）

拒绝什么，往往比选用什么更能定义一套架构的边界：

| 刻意拒绝的模式 | 造成的本体错位 | 本项目的替代方案 |
| --- | --- | --- |
| **全局注册表 / Service Locator**（`HarnessProducts` / `implementations` 注入） | 把静态发现中心化并硬编码，将执行类型泄漏到下游配置与应用层 | `agentrig.harness.__all__` 显式导出 + `Factory.name` 精确解析 |
| **运行期发现 + 磁盘缓存失效机**（`ModelConfig` / `models.json`） | 捏造了一个既非静态蓝图又无法保证符合外部现实的**伪本体** | 构建前静态直查（`ProviderConfigBuilder` / `HarnessFactory`），构造期固定 `ModelSpec` |
| **平行结果字段 + 平行事件类**（`Harness._status` / `AgentEvent` / `AgentErrorKind`） | 将记录（范畴 ④）混入运行设施（范畴 ③），或平行复制 `TurnContext` 与 `ToolCall.status` 已有语义 | 共享 `AgentResult`（闭合 `AgentResultStatus`）+ `deserialize` 直出 `TurnContext` + `HarnessState` |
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
