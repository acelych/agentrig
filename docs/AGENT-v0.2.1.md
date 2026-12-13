# Agent 执行包：v0.2.1 历史契约

> 留存旧版 API、配置、沙箱与协议细节供迁移对照。当前设计以 [AGENT.md](AGENT.md) 为准。

本文讨论通用 Agent 执行包的参与者、用例、功能边界与结构模型。它协调调用方任务、上下文、模型执行和系统工具，业务流程由调用方管理。`agentrig` 下的 agent、harness、exec 集中在同一 Python 包，执行依赖方向为 **agent → harness → exec**；具体 Harness 实现继承公共基类。

**范围与状态：本文是独立 Python 包 `agentrig` 的设计基线。** Agent 是工作对象，持有配置、所选 Harness 和常驻 Execution（`agent.exe`），支持上下文管理器协议（`with Agent(builder) as agent:`）与同步／流式／异步调用（`run`／`stream`／`arun`／`astream`）；调用方直接通过 `AgentContext()` 创建并持有上下文实例。包入口为 `agentrig`。独立 Builder 在未配置全局默认时默认 harness name 为 `native`，另一产品为 `opencode`；Builder build 时从 `agentrig.harness.__all__` 解析同名具体 HarnessFactory，不保存 Factory 类型或产品注册表。`EnvConfigBuilder.HOME`、`HOME_CONTEXTS`、`HOME_CACHE` 是公开类级目录基线，初值分别为 `~/.agents/agentrig` 及其 `contexts`／`cache` 子目录；它们不属于 Builder 蓝图输入。默认 `HOME/config.json` 由 `AgentConfigBuilder.readHomeConfig()`／`writeHomeConfig()` 统一读写，保存 `provider_config` 与可选全局默认项；`scripts/config.py` 只调用 Builder 接口维护它。Builder 自身的全量静态配置快照可通过 `save(path)` / `load(path)` 序列化到任意独立文件，与全局默认文件完全解耦。下游应用通过公开 Builder 接口注入自身的产品选择、模型和资源声明。

**建模目标：明确执行包的共同能力、接口职责和产品扩展方式。** [调研](research/harness-products-and-modeling-evidence.md) 记录产品机制与差异。产品目标与扩展接口见 1.0、1.3，结构模型见第 3 节。

业务编排、领域工具和完成条件由下游应用拥有；通用执行包只通过显式参数、来源和资源声明接入下游。提取来源与包名迁移见 [MIGRATION.md](MIGRATION.md)。

## 1. 问题、需求与已有基础

### 1.0 产品用例：工作、配置与扩展

建模主体是执行包提供的 Agent／harness 软件能力。角色按交互目标区分，同一人或下游应用可以承担多个角色：使用者借助它完成工作；配置维护者使它适用于工作；扩展开发者接入新的执行实现或工作能力。CLI、GUI 与 Python 是同一能力的交互入口。

```mermaid
flowchart LR
    User["«actor»<br/>使用者"]
    Maintainer["«actor»<br/>配置维护者"]
    Developer["«actor»<br/>扩展开发者"]
    subgraph Product[Agent／harness 软件能力]
        Work([UC-01 委托任务并取得成果])
        Session([UC-02 延续已有工作会话])
        Configure([UC-03 配置 Agent 的工作方式])
        IntegrateCapability([UC-04 接入新的执行实现或工作能力])
        Context([组织本次工作的模型上下文])
        Interaction([与模型开展任务交互])
        Restore([恢复已有会话的工作基础])
        Action([执行工具操作并反馈结果])
        Work -.->|«include»| Context
        Work -.->|«include»| Interaction
        Session -.->|«include»| Restore
        Session -.->|«include»| Work
        Action -.->|"«extend»<br/>模型请求工具操作且允许执行"| Interaction
    end
    User --- Work
    User --- Session
    Maintainer --- Configure
    Developer --- IntegrateCapability
```

采用普通 Mermaid 图元表达 UML 用例语义：角色框、椭圆用例、系统边界和关系分别表示 Actor、Use Case、Subject 与 Association／Include／Extend。

- `«include»` 从基础用例指向必须纳入的共同行为。处理任务需要组织本次模型上下文、开展模型交互；延续会话还需要恢复已有工作基础，并复用处理任务的行为。原生会话历史的存储方式由具体产品决定。
- `«extend»` 从可选行为指向被扩展的用例。工具执行扩展“与模型开展任务交互”，扩展点是处理模型的行动请求，条件是请求了工具操作且该操作被允许；纯对话不触发该扩展行为，拒绝或执行失败属于相应异常场景。
- 配置工作方式和接入新能力分别对应独立用例。任务执行以已绑定的工作配置为前提；配置与运行对象的关系由结构图表达。

图中的共同行为说明用例间的关系；指导、材料、工具和环境的具体要求见用例说明。

| 用例 | 最小目标 | 各产品可自行决定的细节 |
| --- | --- | --- |
| UC-01 委托任务并取得成果 | 提供要求和材料，Agent 在配置的能力与环境中工作，返回任务成果及执行情况 | 工作模式、工具名称、界面和原生事件格式由产品决定；业务完成由下游核验 |
| UC-02 延续已有工作会话 | 在已保留工作基础上补充要求、继续处理 | 产品内部历史、分支、记忆与压缩由产品实现；调用时检查原生恢复支持及兼容条件 |
| UC-03 配置 Agent 的工作方式 | 选择执行实现／模型，提供指导、材料来源、可用能力和环境约束 | 供应商配置、技能目录、原生提示词（prompt）输入位置与审批界面由各产品决定 |
| UC-04 接入新的执行实现或工作能力 | 增加 harness，或通过扩展接口提供指导／工具／运行资源 | 新增 harness 遵循公共契约；工具等扩展按实现能力接入，Python 工具回调的支持范围因实现而异 |

观察、取消、错误处理与资源回收属于交互过程和异常路径。用例描述工作目标，共同能力与扩展接口见第 1.3 节。

### 1.1 上下文组成与产品差异

AgentContext 以常驻内容和多轮正文组织托管上下文。SystemContext 保存 meta、tools 和 `skill_name -> (skill_cue, skill_path)`；ProjectContext 保存稳定正文和文件；Prompt 保存本轮 content、files 与引用技能名列表 `skills`。系统提示词、技能发现、项目约定（如 AGENTS.md）、对话和工具定义的最终投放方式由具体产品决定。

下表列出产品机制及相应的设计关注点，依据见 [研究第 4—5 节](research/harness-products-and-modeling-evidence.md#4-需要纠正的组成认识)：

| 主题 | 产品机制 | 设计关注点 |
| --- | --- | --- |
| 上下文与历史 | pi 区分会话树、活动分支、消息转换和模型服务请求；Hermes 区分持久历史、缓存提示词和仅用于本次请求的上下文选择 | 分别说明来源记录、持久历史、运行状态与模型输入的关系 |
| 常驻指导与技能发现 | OpenCode 在 skill 工具描述中列技能；pi 的系统提示组织受所选工具影响；Hermes 有固定技能与可变索引、缓存及临时附加的不同机制 | 明确技能发现提示的输入位置、内容更新方式及生效时点 |
| 工具与反馈 | pi 区分模型 content、界面 details 和不发送给模型的 structuredContent；Hermes 使用不同处理协议，部分工具由执行循环处理 | 分别说明工具定义、发现、授权、执行和结果展示的职责 |
| 运行环境与执行位置 | Claude Code 的 Bash sandbox 只覆盖部分工具；pi 默认工具和扩展沿用宿主权限；Hermes 提供多种终端执行后端 | 逐项说明工具的执行环境和隔离覆盖范围 |
| 指导、记忆与扩展 | 产品具有项目规则、跨会话记忆、hooks、子 agent、资源发现和嵌入接口等机制 | 根据使用需求确定接入方式和对应的扩展接口 |

AgentContext 承载调用方托管的常驻上下文和可编辑 turn 列表；具体产品还可有原生指令与历史。来源归属、转换与交付规则见第 4 节。

调用方提供任务目标、指导、材料、可用外部入口、完成要求及资源约束。执行包通过公开参数和显式配置负责通用执行，不解释调用方的领域状态。依赖方向为调用方依赖执行包。

| 需求 | 已有基础 | 需要保持的边界或当前范围 |
| --- | --- | --- |
| 对话式工作与任务交付 | Agent、AgentContext、AgentResult、Harness 内部运行入口 | 调用方显式提供 `AgentContext()` 与 Prompt（支持简易构造），可选 `run`／`stream`／`arun`／`astream`；Agent 支持 `with` 语句，构造时创建常驻 `exe`，close 时释放 |
| 常驻内容与完整上下文 | PersistContext、TurnContext 子类、产品 HarnessSerializer／HarnessContext | persist 保存 system／project，Prompt 保存本轮正文、文件与技能名列表 `skills`，turns 是调用方可直接增删改排的异构有序列表；运行与 token 统计复用同一产品投影规则 |
| 适配不同 harness | HarnessFactory 抽象工厂、产品 Harness／Serializer／Context、单 harness 配置 | 公共生命周期统一，产品配置和所需白名单路径由具体 Factory 声明和校验 |
| 执行系统工具 | Execution、ExecutionResult、原生工具事件 | Native 只提供显式授权的 `run_command`；工具执行进入 exec 约束范围，OpenCode 使用其原生工具；标准 ToolCall 覆盖 8 类高频工具 |
| 沙箱及资源回收 | RequiredPath、EnvConfig、Execution | `RequiredPath(path, writable, owned)` 区分授权与产品私有资源；sandbox build 自动合并 Factory 声明和调用方 `paths` 进生效 `EnvConfig.paths`，并由 EnvConfig 独占创建、持有和回收 `owned=True` 的 cache 目录；host 跳过沙箱专用路径发现；`Execution` 随 Agent 存续且不持有配置状态，仅按 `cfg.env` 运行态落实原路径白名单不做虚拟映射 |
| 会话恢复 | AgentContext、上下文目录、产品 Context | 托管历史由调用方持有或经 `AgentContext.load(id, directory=None)` 加载；省略目录时直接使用 `EnvConfigBuilder.HOME_CONTEXTS`，产品原生会话只用于一次 Harness 运行内的投影，不成为 AgentContext 字段 |
| 判断任务成果 | AgentResult 与调用方持有的 AgentContext | AgentResult 描述执行终态；调用方按自己的目标判断成果是否可用 |

### 1.2 设计约束

- 执行职责分为 Agent 编排、HarnessFactory 产品构造、Harness 产品运行与 exec 系统操作；运行配置值与上下文定义在 utils，静态配置目录读写和构造由 `agentrig/utils/configbuilder.py` 的 AgentConfigBuilder 负责。ProviderConfigBuilder 提供静态方法取得并验证 provider 的 ModelSpec；具体 HarnessFactory 通过类方法提供产品或安装配置声明的 ModelSpec。构建采用调用方选定的模型规格，磁盘 `cache/` 承载可重建的加速提示。
- Agent 通过 Harness 协调执行，双方通过通用 AgentContext 交换上下文；Prompt、Reasoning、Answer 和 ToolCall 都是 TurnContext，ToolCall 再分为 8 个标准工具子类和 CustomToolCall。
- Builder 保存 HarnessConfig(name, options)，build 时导入 `agentrig.harness`，只检查 `__all__` 明确导出的 HarnessFactory 具体子类，并按 Factory.name 精确匹配。选中的 Factory 以 `validate(builder)` 完整核实安装、可执行性、provider、模型与 options（含 `model.effort` 诚实校验与非交互拒绝 `"ask"`）；仅在 sandbox 模式下，`getRequiredPaths(env_vals, home_cache)` 使用显式环境和 Builder 派生 cache 返回 `RequiredPath` 值声明，自动并入 `EnvConfig.paths`，其中 `owned=True` 的绝对 cache 子目录由 EnvConfig 独占创建和回收，host 不受沙箱检查影响。Factory 复用公共的 POSIX 只读依赖发现，具体产品仍负责自身资源；`createHarness(config)` 原子创建同产品 Harness 与无状态 Serializer。Factory 不进入 Config，也不由 Agent 长期持有。
- Agent 构造时创建常驻的 Execution（`agent.exe`，与 Agent、Harness 生命周期同构），运行期动态环境变量统一归口 `agent.cfg.env`（`getEnv()`／`setEnv`／`updateEnv`／`unsetEnv`）维护。单次调用创建唯一 `AgentResult`（`status: Status`，无 `error_kind`）、复位取消信号，并把常驻 `exe`、上下文、结果及可选 `on_turn` 交给 `Harness.run`。Harness 公开自己的生命周期状态，经模板方法完成投影后委托 `_run`；具体产品消费 `ExecutionResult`，在实际输出边界调用 `deserialize(source) -> list[TurnContext]`。OpenCodeContext 可按已消费 part 增量译出，NativeContext 承载单次请求或响应的 OpenAI-compatible messages；不引入平行事件类。
- Harness 与 Execution 由 Agent 组合持有并串行运行；`Agent.cancel()` 请求常驻 `agent.exe` 取消当前活动进程，`Agent.close()`（以及 `with` 退出时的 `__exit__`）统一关闭 Harness、Execution 并释放自有资源。
- Agent 会话和状态均不设总运行时限，也不按预算设置启动条件或默认自动重试。资源不足时明确失败，必需输入保持完整。
- 调用方根据任务目标判断成果是否可用；模型完成声明、进程退出和工具事件只描述运行事实。

### 1.3 共同能力与扩展接口

公共接口描述任务与会话、上下文交付、模型执行、工具行动和运行环境的共同职责；产品特定机制由具体 Harness 实现：

| 共同核心 | 公共契约需要表达 | 留给具体实现的部分 |
| --- | --- | --- |
| 任务与会话 | 当前要求、调用方持有的上下文及执行结果 | 历史存储、分支、记忆、压缩与原生会话操作 |
| 上下文交付 | 通过 AgentContext 提供指导与材料，区分来源、正文与实际交付 | 原生指导载体、技能发现、额外注入和最终模型请求 |
| 模型执行 | 选择与绑定可用实现／模型，让模型参与工作 | 模型服务（provider）协议、认证、请求格式与模型专有参数；公共基类不依赖特定模型服务 |
| 工具行动 | 明确可用能力及工具行动的实际结果，能力不能扩大授权 | 原生工具集、MCP、插件、参数／结果协议、调度方式与工具实现 |
| 运行环境 | 显式声明所需资源与实际执行约束，落实所声明的覆盖范围 | 具体后端、工具执行位置和适用的隔离策略 |

Agent 通过 Harness 执行模型与工具交互；连续工作由调用方复用或加载 AgentContext，产品原生会话不进入公共 Context。

扩展优先复用已经存在的边界：

| 扩展位置 | 接入方式 | 职责范围 |
| --- | --- | --- |
| 新 harness | 导出具体 HarnessFactory，并提供同名产品的 Harness、Serializer、Context | Factory.name 是 Builder 匹配键；Factory.validate 的 docstring 和缺项错误是配置要求入口 |
| 指导与材料的装配 | AgentContext 的 system／project／Prompt 路径与 `skills` 字段、具体产品 Serializer；正文由调用方组合 | Serializer 以 `cfg.env.workspace` 解析相对 Path 并投影 `Prompt.skills`，双向转换 AgentContext 与产品 Context；技能发现、记忆与产品内部历史由具体产品管理 |
| 模型与工具的接入 | 具体 Factory 的构造和原生扩展机制；Native 产品族内部提供最小模型循环与工具执行 | 模型服务客户端、工具接口与回调支持范围由具体产品决定 |
| 执行资源与隔离 | EnvConfig 提供运行态目录、白名单与动态环境，Execution 落实命令执行 | 可见范围只由 `EnvConfig.workspace`／`paths` 决定；`home`／`home_contexts` 不自动授权，具体产品可精确声明 `home_cache` 子目录；sandbox 校验原路径白名单且不建立虚拟映射，host 不校验并由 harness 负责；非交互运行不等待人工审批，OpenCode 校验拒绝直接传入的 `"ask"`，默认导入按第 5 节的产品规则转换权限 |
| 运行期间协作 | 同一个 AgentResult 逐步记录本次输出与终态；`stream`／`astream` 直接产出新增 `TurnContext` | 产品私有事件由具体实现经 `HarnessContext` 表达并由 `Serializer.deserialize` 译出 |

记忆、子 agent、hooks、会话分支、调度与消息网关的接入方案按具体需求确定，并复用上述扩展接口。

核心责任由 Agent、AgentConfig、AgentContext、HarnessFactory 产品族和 exec 协作承担；Native 产品族作为第二实现检验抽象工厂和序列化边界。

## 2. 包依赖与职责 UML

### 2.1 依赖图

依赖图仅覆盖包内部；外部模型服务与消息数据流不在图中。实线标运行协作，虚线标构造装配依赖；具体实现对基类的继承关系由第 3 节类图表达。

```mermaid
flowchart TB
    subgraph P[agentrig]
        U[utils：运行配置值、模型规格、上下文与通用类型]
        C[utils.configbuilder：根 Builder、子 Builder 与配置持久化]
        A[agent：调用、上下文与结果]
        subgraph H[harness]
            F[HarnessFactory 抽象工厂与公开产品发现]
            R[Harness／HarnessSerializer／HarnessContext 抽象产品]
            O[OpenCode 产品族]
            M[Native 产品族]
        end
        X[exec：Execution、命令结果、隔离与进程回收]
        A -->|配置与上下文| U
        A -->|构造配置| C
        A -->|创建、持有、取消与关闭 Execution| X
        C -->|读取纯值| U
        C -->|按 name 解析并校验 Factory| F
        F -->|原子创建产品族| R
        R -->|使用通用契约| U
        X -->|读取 AgentConfig| U
        A -->|运行协作| R
        O -->|实现产品族| R
        M -->|实现产品族| R
        R -->|消费命令结果| X
    end
```

HarnessFactory 是无运行状态的抽象工厂，公开 `name`、`validate(builder)`、`default(builder)`、`getProvidedModelList()`、`getHarnessOptions()`、`getRequiredPaths(env_vals, home_cache)`、`getPosixRuntimePaths(executable)` 与 `createHarness(config)`；其中 `getPosixRuntimePaths` 统一发现 POSIX 可执行文件真实目标、加载器／共享库目录、DNS 与 TLS 只读依赖。`getRequiredPaths` 返回不可变 `RequiredPath(path, writable=False, owned=False)` 值；`owned=True` 仅允许绝对、可写、尚不存在且实际位于 `home_cache` 下的目录，表示由 EnvConfig 独占创建并回收，不再从路径存在性猜测所有权。Builder 只从 harness 包 `__all__` 解析具体 Factory；Factory.validate 的 docstring 说明配置要求，校验错误列出已提供和缺失字段名但不泄露值；Factory.default(builder) 读取该产品本机安装的真实默认配置并同步写入自身 `name`，`HarnessConfigBuilder.default` 在候选 Builder 上执行并仅提交允许字段。仅在 sandbox 模式下，build 才把 Factory 声明合并进运行态 `EnvConfig.paths`（原始静态 `paths` 留在 `cfg.builder.env`），并将 owned 路径交给 EnvConfig；host 跳过沙箱专用路径发现。Factory.createHarness 原子创建同产品 Harness 与无状态 Serializer。Factory 不写入 Config，也不由 Agent 长期持有。

执行职责集中在 `agentrig` 包内，Agent 编排代码位于包根模块。通用配置与上下文契约归 utils，Builder 也归 utils 的构造层，布局如下：

```text
agentrig/
  __init__.py         # Agent 与明确的公共出口
  agent.py            # Agent 工作对象
  clits/              # CliTool、CliToolResult、固定薄客户端与 agentrig-cli-tools Skill 目录
    __init__.py
    clits.py
    client.py
    AGENTRIG_TOOL
    agentrig-cli-tools/
      SKILL.md
  utils/config.py     # AgentConfig、HarnessConfig、ProviderConfig 与 ModelSpec 等值
  utils/configbuilder.py  # AgentConfigBuilder、ProviderConfigBuilder、持久化及嵌套 Builder
  utils/misc.py       # 公共 Status 枚举、JsonValue 类型别名与无状态 Json 文本解析
  utils/              # AgentConfig、AgentContext、AgentResult 等通用值与上下文契约
  harness/            # 抽象工厂、抽象产品、公开 Factory 出口与具体产品族
  exec/               # Execution、ExecutionResult 及系统执行机制
  prompts/            # 通用系统／工具资源
```

普通装配函数属于包的构造入口。包初始化、包资源读取、环境变量处理、提示词组合与路径授权遵守第 2.2 节的依赖规则。

### 2.2 依赖规则

| 所在位置 | 可以依赖 | 不可以依赖 |
| --- | --- | --- |
| `agentrig` | utils 配置/上下文、`utils.configbuilder` Builder、HarnessFactory／Harness 抽象合同、exec.Execution、标准库 | 具体产品类和 ExecutionResult；下游 Config、业务提示词、领域类型和业务 CLI |
| `agentrig.harness` 抽象合同 | utils 配置/上下文契约、Builder 的只读校验接口、exec、标准库及上游通用提示词资源 | 具体模型供应商协议、Agent 执行主体、下游业务对象 |
| `agentrig.utils.config` | 自身值对象、标准库 | Agent/Harness/exec 执行实现、产品协议、下游业务对象 |
| `agentrig.utils.configbuilder` | utils 配置值、全局默认配置读取与 Builder 配置快照持久化、Provider 网关发现协议、`agentrig.harness.__all__` 公开 Factory、标准库；只保存 harness name/options 纯值 | 实例化 Harness、创建 exec／Agent、依赖下游业务对象；把已解析 Factory 或发现结果保存进 AgentConfig |
| `agentrig.harness` 具体产品族 | HarnessFactory／Harness／HarnessSerializer／HarnessContext、exec、utils 契约、AgentConfig 及原生协议 | 运行时越过 AgentConfig 持有 EnvConfig、ProviderConfig 或 ModelSpec；Agent 执行主体、下游应用及其配置文件协议 |
| `agentrig.exec` | utils.AgentConfig、标准库及系统设施 | 直接持有 EnvConfig 或其他 AgentConfig 子配置；Agent 执行主体、harness 状态和原生事件、下游 Config、业务命令或源码位置；运行时推断或增加可见路径 |
| `agentrig.utils` | 自身值对象、标准库、包资源读取 | Agent/Harness/exec 执行实现、产品协议、下游业务对象 |
| 下游应用 | 包的公开入口与值类型 | 包私有运行句柄；不得要求包回读下游全局设施 |

AgentConfig 聚合三块运行态子配置——`harness : HarnessConfig(name, options)`、`provider : ProviderConfig(spec, model)` 与 `env : EnvConfig`（含 build 时从 Builder 类常量冻结的 `home`、`home_contexts`、`home_cache` 与生效运行态 `workspace`、`owns_workspace`、`paths`、`owned_paths`、`mode`、`getEnv()`）——并公开持有构建期克隆的静态蓝图快照 `builder : AgentConfigBuilder`；它是运行时配置和配置资源的唯一管理者，不持有 Factory 或文件持久化接口。除 Builder 构建链外，Agent、Harness 和 exec 只与 AgentConfig 对接。默认 `EnvConfigBuilder.HOME/config.json` 保存 `provider_config` 与可选全局默认项，目录基线及运行环境绝不进入该全局默认文件；调用方经 `AgentConfigBuilder.default()` 读取后仍可覆盖真正的蓝图字段。`builder.save(path)` / `AgentConfigBuilder.load(path)` 完整序列化并恢复 Builder 的实例静态字段；env 蓝图只含 `workspace`、`paths`、`env_vals`、`mode`，不含三个类级目录常量。options 是自由 JSON，公共层校验形状、冻结并深拷贝，具体键由 Factory.validate 校验。Builder 管理全局默认读取、独立配置文件序列化／反序列化、静态 provider 资源查询、Factory 解析与构建；不存在独立 ModelConfig。

调用方注入提示词组合回调时，上游不导入下游调用方；接口只约束通用参数与返回值，业务含义由回调闭包及其拥有者解释。

### 2.3 协调责任

**Agent 负责协调任务与执行契约，HarnessFactory 负责产品族构造，Serializer 负责双向上下文投影，具体 Harness 负责模型响应、工具迭代和在实际输出边界调用反投影，exec 负责系统操作与隔离。**

| 对象 | 职责 |
| --- | --- |
| 调用方 | 提供目标、指导、材料和显式外部能力，判断执行结果是否满足自身目标 |
| Agent | 持有 `cfg`、所选 `Harness` 与常驻 `Execution`（`exe`），支持 `with` 上下文管理，提供 `run`／`stream`／`arun`／`astream`，在调用方线程安全追加 `context.turns`，返回或末尾产出权威 `AgentResult` |
| AgentContext | 由调用方通过 `AgentContext()` 直接创建并持有，保存 `persist` 与可编辑 `turns`；不保存运行环境、取消、能力或产品会话字段 |
| HarnessFactory | 按 name 被 Builder 解析；验证 Builder，提供产品模型／options／所需原路径，原子创建匹配 Harness 与无状态 Serializer |
| HarnessSerializer／HarnessContext | 无状态双向转换 AgentContext 与具体产品上下文；`deserialize(source)` 把产品原生结构译为 `list[TurnContext]`，消费方式由具体 Context 决定；运行和 `tokenUsage` 复用同一投影规则 |
| Harness | 持有 cfg，管理公开 state 和单次运行模板流程（`run` → `_run`），组合拥有无状态 Serializer；消费 Agent 传入的 Execution 与 AgentResult，经可选 `on_turn` 推出增量 turn |
| 具体 Harness | 实现 `_run`，消费同产品 Context，调用原生产品，解析模型响应，处理工具反馈与原生会话，按会话真实完成态更新 `AgentResult.status` |
| exec | `Execution` 随 Agent 常驻（`agent.exe`），不持有配置状态；每次 `execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 从 `cfg.env` 读取生效 `workspace`、`paths` 与 `getEnv()`（叠加单条命令 `env` 覆盖），支持流式管道回调、取消、进程组终止（`terminate`）与关闭并返回 `ExecutionResult` |

调用方可以显式授权模型访问命令或服务。NativeHarness 的 `run_command` 只执行经过产品配置允许的命令。

### 2.4 外部视角与单一包入口

**外部看到的是一个可配置、可复用的 Agent 执行器。** 调用方为它选择执行实现、提供指导与执行条件，再提交任务，取得结果或继续已有会话。agent／harness／exec 是内部责任划分，调用方通过单一入口使用。

包名为 **`agentrig`**，根入口导出 `Agent`、`AgentConfig`、`AgentConfigBuilder`、`EnvConfigBuilder`、`ProviderConfigBuilder`、`CliTool`、`CliToolResult`、`ApiFormat`、`ModelSpec`、`ProviderSpec`、`AgentContext`、`AgentResult`、`Status`，以及调用方编辑上下文所需的上下文与 ToolCall 类型。配置值与上下文定义在 utils，Builder 定义在 `utils/configbuilder.py`，CLI 工具契约、固定薄客户端与 Skill 文档目录定义在 `clits/`。`HarnessFactory`、`Harness`、`HarnessSerializer`、`HarnessContext` 与 `RequiredPath` 是 `agentrig.harness` 的扩展合同；Builder 只经公开出口解析产品。`EnvConfigBuilder` 暴露 `HOME`／`HOME_CONTEXTS`／`HOME_CACHE` 类常量；`EnvConfig` 冻结这三个目录值，并只保存运行态 `workspace`、`owns_workspace`、`paths`、`owned_paths`、`mode` 与动态环境接口（`getEnv`／`setEnv`／`updateEnv`／`unsetEnv`），静态蓝图输入留在 `AgentConfig.builder` 快照中。具体产品 Context 和原生事件留在产品边界。

普通调用使用 `Agent`、`AgentConfigBuilder`、`AgentContext` 与 `AgentResult`；`Agent` 直接承担任务，支持 `with Agent(builder) as agent:`，提供 `run`／`stream`／`arun`／`astream`。高级接入与具体实现扩展复用已有设施：

| 使用场景 | 使用入口与公共名称 | 对外含义 |
| --- | --- | --- |
| 普通／流式／异步任务调用 | `Agent`、`AgentConfigBuilder`、`Prompt`、`AgentResult`、`Status` | 组合 Builder 后构造 `with Agent(builder) as agent:`，调用 `run`/`stream`/`arun`/`astream(context, prompt)`（接受 `Prompt`、`str`、`(str, files)` 或 `(str, files, skills)`），读取结果或按产品交付时机接收 `TurnContext` |
| 声明指导与材料 | `AgentContext` | 直接 `AgentContext()` 创建并编辑 `persist.system`／`project` 和 `turns` 有序列表；产品 Serializer 负责投影 |
| 保存或延续对话 | `AgentContext.defaultDirectory`／`save`／`load`／`listContexts` | `AgentContext()` 新建调用方持有的实例；省略目录时使用 `EnvConfigBuilder.HOME_CONTEXTS`，也可显式传任意 contexts 目录，无需先构造 `Agent` |
| 设置执行约束与常驻环境 | `EnvConfig`、`Agent.cfg.env`、`Agent.exe` | 调用方在 Builder 设置工作区、额外可见路径、初始环境变量与模式；运行期动态环境变量通过 `agent.cfg.env.setEnv/updateEnv/unsetEnv` 维护；Agent 构造时创建常驻 `agent.exe`，`close()` 时关闭 |
| 挂载自定义 CLI 工具 | `CliTool`、`CliToolResult`、`Agent(builder, cli_tools=...)` | 通过继承 `CliTool`（声明抽象类属性 `name`/`desc`，实现 `schema()`，按需覆写 `hookQuery()` / `hookReply(data)`）在构造 `Agent` 时挂载单个或多个工具；每轮运行自动以 `agentrig-cli-tools` skill 注入指引、配置 `AGENTRIG_TOOL` 命令与环境变量、起停 IPC 子线程并通过 `MyTool.fetch(result)` 取出本轮 `CliToolResult` |
| 接入新 harness（扩展点） | `HarnessFactory` 产品族 | 导出具体 Factory，并提供匹配的 `Harness`（实现 `_run`）、无状态 `Serializer`（实现 `serialize`、`deserialize` 与 `tokenUsage`）与 `Context`；无需修改名称映射表 |
| 使用执行设施（扩展点） | `agentrig.exec.Execution`／`ExecutionResult` | 具体 Harness 从 `run`/`_run` 参数取得常驻 `Execution`，执行命令（可附单条命令 `env` 覆盖及 `on_stdout`/`on_stderr` 回调）并消费 `ExecutionResult`；不自行创建 Execution，也不把命令结果直接并入 `AgentResult` |

原生事件解析、产品内部历史与工具执行状态不进入普通调用接口。`agentrig` 根入口只导出本节首段列出的普通调用类型；扩展作者分别从 `agentrig.harness` 与 `agentrig.exec` 导入产品合同和 Execution／ExecutionResult。常驻 Execution（`agent.exe`）随 Agent 生命周期存续，运行期动态环境变量由 `agent.cfg.env` 统一维护。

调用形式如下：

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext

builder = AgentConfigBuilder.default().harness.name("opencode")
builder.env.workspace(Path("/project"))
with Agent(builder) as coder:
    context = AgentContext()
    result = coder.run(context, "检查项目，修复失败的测试")
    print(result.text)
```

如果 `~/.agents/agentrig/config.json` 已配置全局默认（如 `default_harness` 与 `default_model`），简单下游可直接一行开箱即用：

```python
with Agent(AgentConfigBuilder.default()) as agent:
    result = agent.run(AgentContext(), "帮我总结这段日志")
```

Builder build 时解析唯一 Factory 并调用 `validate(builder)`。加载产品本机默认配置使用 `builder.harness.default(target)`。未配置全局默认时独立 Builder 默认 `host` 和 `native`。sandbox 下产品使用显式 `env_vals` 和 `HOME_CACHE` 声明运行依赖；OpenCode 的临时材料位于每个 Agent 独占的 `cfg.env.home_cache / "opencode" / "agent-*"` 精确授权中，非交互权限须明确为允许或拒绝，`"ask"` 在校验时报错。

### 2.5 Agent 对象与输入契约

#### 会话压缩记录

`Compaction` 是根入口导出的 `TurnContext` 子类，构造为 `Compaction(content, replaces_through, continuation=None, *, id=None)`。`content` 是非空的会话摘要，`replaces_through` 是被替代历史前缀最后一个 turn 的 ID；`continuation` 是产品压缩后已写入有效会话、用于后续模型输入的非空续跑提示，未生成时为 `None`，不声称模型已读取或执行它。它不是用户答案，也不是 `ReasoningState.SUMMARY` 所描述的推理摘要。记录没有执行句柄、原生会话 ID 或独立生命周期。

`AgentContext.turns` 保留全部历史并追加压缩事实，不删除旧记录。压缩记录只允许引用本列表中位于自身之前的唯一 turn；缺失、重复身份或向后引用由 `AgentContext.validate()` 拒绝。有效投影以摘要替代截至 `replaces_through` 的前缀，保留该边界之后、压缩记录之前的尾部，再接续压缩后的交互；续跑提示位于该尾部之后。多次压缩需按相同规则得到可验证的有效序列，不把已被替代的历史重新送给模型。调用方编辑历史时负责同时维护引用；保存、加载和 fork 保留记录和引用身份。JSON 使用 `type: "compaction"`、`id`、`content`、`replaces_through`、`continuation`。

投影必须先确定有效历史，再解析文件、技能和工具回放结构；已经被摘要替代的旧材料不再成为下一轮运行依赖。公共 Agent 在交付新 turn 时同样检查身份唯一性和压缩引用，不能交付悬空记录。OpenCode 首版只接受新压缩前缀覆盖旧压缩记录的连续形态；尾部重新包含旧摘要对或无法保留原生消息分组时返回 `UNSUPPORTED`，不擅自调整边界。

OpenCode 根据权威 export 中已完成且无错误的摘要 assistant 与其父 compaction 标记配对，依据原生消息到公共 turn 的映射确定前缀边界。支持单一非空文本摘要、可映射的尾部、可识别的自动续跑提示与可验证的重复压缩。摘要不计入 `AgentResult.text`，内部续跑不额外变成 `Prompt` 或 `Answer`。同产品再次投影时重建已完成的摘要消息对、尾部引用及续跑提示，不重新调用模型生成摘要。原生消息在轮内含多个 parts 时，边界必须落在可映射的公共 turn 边缘；不能从文本猜测身份。

OpenCode CLI 的 NDJSON 不提供足以区分普通回答、摘要和内部用户消息的权威元数据，因此先缓存事件，在最终 export 验证后按权威顺序交付 turn。`stream`／`astream` 仍返回同一组有序记录，但本产品在 export 前不交付未经分类的内容。坏 export 或断链、未完成摘要属于协议失败；良构但无法表达的溢出重投（`overflow`）、模型可见未知内部消息、非单文本摘要或不可定位边界属于不支持的产品结构，不得静默降为普通文本。无法恢复的部分不得作为成功记录交付。Native 对含 Compaction 的输入返回 `UNSUPPORTED`。

OpenCodeContext 的 `observed_parts` 持有本轮 NDJSON part 观测证据（按消息／part 身份索引），`document` 在 export 后持有权威文档，二者分别表示观测与核验来源；`consumed` 只标识已交付记录。`readExport()` 不将证据转交给 Harness，`deserialize(source)` 始终从产品上下文取得证据，保持公共 Serializer 签名。通用调用表中的流式交付指按产品提供可信记录的时机产出，不保证所有产品实时交付；OpenCode 明确延迟至 export。

export 已核验的有效前缀仍应交付；遇到未完成或非法 part 时在该处停止，不跳过后继续交付。实际运行失败或协议错误优先于能力不支持。取消后可在同一执行边界内尝试有界 export 收尾，记录已完成且能核验的前缀，最终状态仍为取消；收尾不能使会话重新继续执行。无法取得 export 时不从 NDJSON 猜测答案。

有界取消收尾使用 `Execution.execute(..., timeout=..., cleanup=True)`，仅对明确的资源回收／记录导出命令使用，要求正的有限 timeout。它不清除公开取消标记；普通 execute 仍拒绝在已取消状态启动。Execution 用构造期声明的 `_cancel_generation` 记录每次取消请求，以独立短锁 `_cancel_lock` 原子维护代数、标记与收尾基线；不得在该锁内启动、等待或终止进程。收尾启动时取本地基线，启动后的新取消请求仍会中断该命令。先前已收到的请求允许合并为“会话已取消、正在收尾”，不能因收尾使 `cancellationRequested()` 变为假。该选项不用于模型会话，也不改变下一轮开始时的正常复位。

OpenCode 命令环境设置 `OPENCODE_DISABLE_PRUNE=1`，避免工具结果被另行替换为占位符而失去公共记录语义；这不禁用自动 compaction。导入或导出出现已有工具 prune 标记时明确拒绝，不忽略标记重放原输出。导入消息时间必须早于本轮新消息，保持历史顺序。

#### 2.5.0 API 设计哲学

使用者通过 `agent.run(context, prompt)`（或 `stream`／`arun`／`astream`）委托工作：`prompt`（`Prompt` 实例、字符串、`(content, files)` 二元组或 `(content, files, skills)` 三元组）说明本次要求、文件与引用技能，上下文提供材料、规则和已有对话。Agent 返回本次执行记录，调用方按自己的任务目标判断成果是否可用。

##### 连续工作时，哪些状态应当保留？

同一个 Agent 连续运行时可以读取上次写入工作区（`cfg.env.workspace`）的文件，并通过 `agent.cfg.env`（`getEnv()`／`setEnv`／`updateEnv`／`unsetEnv`）维持跨 run 的常驻环境变量与执行边界（即使底层 `bwrap` 按单次子进程实现，常驻环境状态也是面向使用者的产品语义）。对话保存在调用方持有的 `AgentContext` 中：传入新 `AgentContext()` 可以在同一工作区开始新对话，沿用原上下文则保留已有交互，包括取消前已追加的轮次。

Builder 保存构建意图，每个 Agent 的 `AgentConfig` 统一管理运行配置和资源。`EnvConfigBuilder.HOME`／`HOME_CONTEXTS`／`HOME_CACHE` 是类级目录基线，不是实例输入；`build()` 将当时的三个值显式冻结为 `EnvConfig.home`／`home_contexts`／`home_cache`，并把当时的 Builder 独立克隆一份挂在 `AgentConfig.builder` 上。独立蓝图输入（`workspace`、`paths`、`env_vals`、`mode`、完整 `providers` 与选中 `model`）唯一留在 `cfg.builder` 快照中；运行态 `EnvConfig` 只保存生效的 `workspace`、`owns_workspace`、`paths`、`owned_paths`、`mode` 与 `getEnv()`，运行态 `ProviderConfig` 只保存生效的单个 `spec` 与 `model`。派生新配置时直接经 `AgentConfigBuilder(cfg.builder)` 复制该快照，新配置的目录取当前 Builder 类常量。`home` 与 `home_contexts` 绝不自动并入白名单；产品只能精确声明所需的 cache 子目录。

##### 更换执行产品时，哪些约定应当保持一致？

更换执行产品时，调用方仍用 Prompt 和上下文表达任务。具体 Harness 负责转换输入并判断当前 turns 是否可无损表达；不支持的产品结构返回 `Status.UNSUPPORTED`。

调用方通过 `builder.env.paths(...)` 授权任务材料和客户端等额外路径；sandbox `build()` 调用 `Factory.getRequiredPaths(env_vals, EnvConfigBuilder.HOME_CACHE)`，将 `RequiredPath` 声明的产品解释器、二进制、包资源、公共 POSIX 依赖及每个 Agent 的精确 cache 子目录合并进运行态 `cfg.env.paths`，并将显式 owned 目录冻结到 `cfg.env.owned_paths`；host 跳过该步骤。共享 POSIX 发现只声明可执行路径、解析后的目标文件及系统运行依赖，不自动授权目标父目录；需要伴随资源的产品必须自行精确声明。`Execution` 只按生效白名单落实原路径隔离，不在运行期扩大。

#### 配置接口与使用示例

`Agent(builder)` 让 Builder 解析唯一 HarnessFactory 并调用 `Factory.validate(builder)`；sandbox 模式再合并 `Factory.getRequiredPaths(env_vals, HOME_CACHE)`，host 跳过沙箱路径发现，随后构建 AgentConfig。Agent 使用同一 Factory 创建 Harness／Serializer 和常驻 `Execution`。Factory 不写入 Config，也不由 Agent 长期持有。模型候选仍在构建前由 ProviderConfigBuilder 或 Factory 类方法取得。

根 Builder 只聚合三个子 Builder（`env`、`harness`、`provider`）并提供 `validate()`、`build()`、`default()`、`getProviderList()`、`readHomeConfig()`、`writeHomeConfig()`、`load(path)` 与 `save(path)`。通用 JSON 文本和文件操作通过根入口导出的 `Json` 使用。实例配置字段继续使用同名 callable 和私有存储；目录基线是受控例外，由 `EnvConfigBuilder.HOME`／`HOME_CONTEXTS`／`HOME_CACHE` 三个类常量表达。`AgentConfigBuilder(source)` 接收 `AgentConfigBuilder` 或 `AgentConfig`（直接复制 `source.builder`）并复制全部实例蓝图字段，不复制来源 Config 的目录值，新配置的目录取当前类常量。

字段沿所属对象访问，多词字段用 `snake_case`（如 `env_vals`），动作用小驼峰（如 `getProvidedModelList`）。链式设置返回根 Builder，读取操作返回对应值。`harness.name(value)` 接受产品名字符串或 `agentrig.harness.__all__` 中导出的具体 `HarnessFactory` 子类并保存其名称纯值，`harness.name()` 读取名称；`harness.resolveFactory(target=None)` 从 `agentrig.harness.__all__` 精确解析唯一导出的具体 Factory；`harness.default(target=None)` 查验唯一导出 Factory，在候选 Builder 上委托 `Factory.default(builder)` 显式读取本机产品真实默认配置，核实候选未改写 `env` 且 name 等于 Factory.name 后，按覆盖语义一次性提交 `harness.name`、`harness.options`、`provider.model` 与 `provider.providers`，任何失败或越权修改均保持原 Builder 不变；独立 Builder 在未配置全局默认时默认名称为 `native`。`ProviderConfigBuilder` 通过 `providers(value)`（支持 `Mapping[str, ProviderSpec]` 或 `Sequence[ProviderSpec]`）管理候选池、通过 `model(value)` 选择目标模型，并通过静态方法 `getProvidedModelList`／`verified` 提供构建期网关探测与验证；运行态 `ProviderConfig` 只保存本次生效的单个 `spec` 与 `model`。

`EnvConfigBuilder` 暴露类常量 `HOME = Path.home() / ".agents" / "agentrig"`、`HOME_CONTEXTS = HOME / "contexts"`、`HOME_CACHE = HOME / "cache"`（均以 `Path` 形式存储），提供类方法 `EnvConfigBuilder.home(value)`（无参读取当前 `HOME` `Path`，传参校验并同步设置 `HOME`、`HOME_CONTEXTS = HOME / "contexts"`、`HOME_CACHE = HOME / "cache"` 为 `Path` 后返回 `HOME`），以及 `workspace(value)`、`paths(value)`、`env_vals(value)`、`mode(value)` 四个实例 callable。三个目录不进入 Builder 蓝图文件；测试或独立配置进程切换根目录时推荐直接调用 `EnvConfigBuilder.home(path)`。`workspace` 可留空，表示自动分配 Agent 临时工作区。

`paths` 是调用方为 sandbox 声明的额外授权；sandbox build 自动合并 Factory 路径写入生效 `EnvConfig.paths`，host 不做沙箱资源发现。`EnvConfig.workspace` 天然可读写。`mode` 是 `host` 或 `sandbox`。`env_vals(value)` 设置初始环境变量；运行期动态值统一由 `agent.cfg.env`（`getEnv`／`setEnv`／`updateEnv`／`unsetEnv`）维护，单条命令可局部覆盖。

`harness.options(value)` 整体替换产品选项，传入 `{}` 会清空；`harness.options()` 读取当前值。name 与 options 是 HarnessConfig 的全部字段；配置值不引用 Factory。`build()` 调用匹配 Factory.validate(builder) 解释选项，遇到缺项、未知项、非交互禁止项（如 `"ask"`）、安装或可执行性问题时报告已提供和缺失字段名。冻结后的纯值通过 `cfg.harness` 读取。

调用方用 Builder 选择实现、设置工作区，再将 Builder 交给 `Agent`。provider 来自已保存的 Agent 设置。以下两个 Builder 分别选择 OpenCode 和 Native：

```python
base = AgentConfigBuilder.default().harness.name("opencode").env.workspace(repo)
native = AgentConfigBuilder(base).harness.name("native")
```

既有 Agent 需要派生配置时，直接从 `agent.cfg.builder` 复制蓝图并修改，重新构建后原 `AgentConfig` 和 Agent 保持不变：

```python
next_agent = Agent(AgentConfigBuilder(agent.cfg.builder).env.workspace(other_repo))
```

模型是构造期固定值，归 `ProviderConfigBuilder` / `ProviderConfig` 负责。构建前，配置维护者可直接调用静态方法 `ProviderConfigBuilder.getProvidedModelList(spec)`（接收 `ProviderSpec`），或直接调用具体 Factory 类方法（如 `OpenCodeHarnessFactory.getProvidedModelList()`）取得 ModelSpec；前者无须已保存或已绑定的 Builder 实例即可查询网关，后者只读取产品或安装配置提供的模型，不构造运行实例。选择通过 `builder.provider.model(spec)` 写入；运行期通过 `agent.cfg.provider.model` 与 `agent.cfg.provider.spec` 读取最终固定值。需要不同模型时，从 `agent.cfg.builder` 复制蓝图修改模型并构造新的 Agent。

```python
spec = base.provider.providers()["my-provider"]
models = ProviderConfigBuilder.getProvidedModelList(spec)
selected = models[0]  # 标准 /models 仅提供身份
agent = Agent(base.provider.model(selected))
agent.cfg.provider.model  # 构造期固定值
```

`AgentConfigBuilder.default()` 从 `EnvConfigBuilder.HOME / "config.json"` 一次读取并严格解析全局默认：先确定 Harness 并调用 `harness.default()`，再按顶层键应用 `default_options`、设置 `provider_config`，最后在有 `default_model` 字段时设置模型。`default_options` 省略、为 `{}` 或 `null` 时保留产品选项；非空时只替换同名顶层键，嵌套值整体替换。`default_model` 省略时保留产品默认模型，显式 `null` 清空选中模型。`getProviderList()` 从同一文件只取 provider；两者不接收 home 参数，也不创建或回写全局文件。全局文件读取或解析错误会报错；产品导入在 host 配置阶段可执行有界的原生 CLI 探测，并保留产品自身的告警行为。`builder.save(path)` 与 `AgentConfigBuilder.load(path)` 面向独立蓝图 JSON；其中 env 固定只含 `workspace`、`paths`、`env_vals`、`mode`，不序列化 HOME 系列类常量。Builder 的 `build()` 不隐式读取全局默认文件。

`default_options` 属于该全局默认文件有效的 `default_harness`；harness 省略或为 null 时有效产品为 native。`harness.name(value)` 先校验名称或导出 Factory 类，有效产品变化时原子清空当前 options，同一有效产品保留，非法输入不改变状态。调用方显式设置 harness 后再设置该产品的 options，也可用显式 `provider.model(...)`（包括 `None`）覆盖静态 `default_model`。

全局默认文件位于 `EnvConfigBuilder.HOME / "config.json"`，顶层允许 `provider_config` 与可选 `default_harness`、`default_model`、`default_options`；运行环境和目录常量不进入该文件。独立 Builder 快照顶层固定包含 `env`（`workspace`、`paths`、`env_vals`、`mode`）、`harness`、`provider_config` 与 `model`，实现全部实例蓝图状态往返。两类文件的 `provider_config` 都是自包含 `ProviderSpec.toJson()` 对象组成的数组，每项显式保存 `name`；provider 与 ModelSpec 的既有严格 JSON 规则保持不变。

配置读取与序列化的明确签名与语义见 3.2.1。`AgentConfigBuilder(cfg.builder)` 不读取磁盘；全局默认读取调用 `default()` / `getProviderList()`，蓝图文件调用 `save(path)` / `load(path)`。

`ProviderSpec` 自包含必填 `name: str`、`api_format: ApiFormat`、gateway、api_key、自述 `models` 与可选附加 HTTP 请求头 `headers`（冻结为 `MappingProxyType`，声明 `repr=False` 不入日志；拒绝非法头名、含 `\r`/`\n`/`\0` 的头值、大小写重复键以及覆盖 `Authorization`/`Content-Type`/`Host`/`Content-Length` 等保留头），并提供 `toJson()` / `fromJson(value)` 与 `ModelSpec` 对称（`fromJson()` 兼容省略 `headers` 的既有配置，缺省为空映射）；HOME 配置与 Builder 蓝图中的 `provider_config` 都直接保存 `ProviderSpec.toJson()` 数组，不再用外层名称键补充或重复表达身份。`ProviderConfigBuilder.providers()` 支持 `Sequence[ProviderSpec]` 按 `spec.name` 建索引，也支持调用方提供 `Mapping[str, ProviderSpec]` 并要求键与 `spec.name` 一致。gateway 必须是绝对 HTTP／HTTPS URL 且不含 userinfo、query、fragment、空白或控制字符。ProviderSpec 的 `models` 直接持有 ModelSpec，不再存在 ModelEntry。每个持久化 ModelSpec 都显式包含 provider、api_format、name、efforts、effort、context_window 与 max_tokens 七个字段；provider 与 api_format 必须与父 ProviderSpec 相同，efforts 是字符串数组，effort／context_window／max_tokens 可为 null 但不能省略。`effort=None` 表示能力描述或使用默认推理强度，非空 effort 必须属于 efforts。ProviderConfigBuilder 负责维护 provider 候选池、选定模型并从网关取得、验证 ModelSpec（探测请求附带 `spec.headers`）；最终的运行态 `ProviderConfig(spec, model)`、`HarnessConfig`、`EnvConfig` 与蓝图快照 `builder` 都由 AgentConfigBuilder 在同一次 `build()` 中统一形成并装入 AgentConfig。运行时各 Harness 只通过 AgentConfig 取得配置并组织请求（`Native` 经 stdin 交由 `transport.py` 附带 `headers`，`OpenCode` 投影到 `provider.<name>.options.headers`）。

OpenCode 可在未提供 provider 文档时使用其本机配置运行；需要显式读取本机默认配置或模型候选时，调用方通过 `harness.default(...)` 或直接调用 `OpenCodeHarnessFactory.getProvidedModelList()`：

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext
from agentrig.harness import OpenCodeHarnessFactory

builder = AgentConfigBuilder().env.workspace(repo).harness.default(OpenCodeHarnessFactory)
models = OpenCodeHarnessFactory.getProvidedModelList()
builder.provider.model(models[0])
with Agent(builder) as agent:
    context = AgentContext()
    context.persist.system.meta = "..."
    result = agent.run(context, "...")
```

独立 `AgentConfigBuilder` 默认 name 为 native，`EnvConfig.mode` 默认 `host`；显式选择 opencode 时使用宿主 HOME／XDG 与 OpenCode 原生 config/model/auth/session，但在非交互包下不得静默继承宿主交互式 `"ask"` 权限。应用的 workspace、paths 与 mode 由调用方运行输入提供；是否只接受 sandbox 属于下游策略，host 模式本身不提供隔离。

#### 2.5.1 对象语义和生命周期

| 对象／概念 | 语义 | 生命周期与使用范围 |
| --- | --- | --- |
| Agent | 持有 `cfg`、Factory 创建的 `Harness` 和常驻 `Execution`（`exe`），不另持 Factory 或 AgentConfig 子配置，支持 `with` 上下文管理与 `run`/`stream`/`arun`/`astream` | 构造时让 Builder 解析并校验 Factory、合并产品所需路径并冻结 cfg，随后原子创建 Harness／Serializer 并拉起常驻 `exe`；`close` 运行中拒绝，统一关闭 Harness、`exe` 并释放自有资源；`__exit__` 调用 `close()` 且不吞异常。 |
| AgentConfig | 每个 Agent 唯一的运行时配置资源管理者；Config 值不依赖 Factory | 聚合三块运行态子配置：`harness : HarnessConfig`、`provider : ProviderConfig(spec, model)`、`env : EnvConfig`（含 `home*` 与单份运行态），并公开持有构建期克隆快照 `builder : AgentConfigBuilder`；通过 `close()` / `with` 委托 `env.close()` 释放自有资源。 |
| AgentConfigBuilder | 根构建器，只聚合 `env`/`harness`/`provider` 三个子 Builder，负责全局默认读取（`default`/`getProviderList`）、完整实例蓝图序列化（`save`/`load`）、Factory 解析与候选校验 | EnvConfigBuilder 的 HOME 系列是类常量，不属于蓝图；sandbox build 合并 `Factory.getRequiredPaths(env_vals, HOME_CACHE)`，host 跳过；不把 Factory 写入 Config。 |
| RequiredPath | Factory 声明的不可变路径资源值，包含 path、writable、owned | `owned=False` 只授权已有路径；`owned=True` 显式要求 EnvConfig 独占创建绝对 cache 子目录并在 close 回收，且必须 writable。 |
| HarnessFactory | 无运行状态的抽象工厂 | validate/default/model/options/create 合同保持；getRequiredPaths 只在 sandbox 接收显式 env 和 home_cache 并返回 RequiredPath，可复用不授权可执行目标父目录的公共 POSIX 依赖发现；产品临时目录按 Agent 返回 owned 精确授权。 |
| HarnessSerializer／HarnessContext | 无状态的产品上下文双向投影合同与具体产物 | Serializer 无运行状态、无需关闭；`serialize` 生成同产品 Context，`deserialize(source) -> list[TurnContext]` 翻译产品原生结构；OpenCodeContext 自持消费标识支持增量调用，NativeContext 只承载一次请求或响应的 messages；`tokenUsage` 复用同一投影。 |
| ProviderConfigBuilder | provider 候选池、模型选择及静态网关发现／验证入口 | 通过 `providers(value)` 维护候选池（支持映射或 `ProviderSpec` 序列），通过 `model(value)` 写入选中模型，通过静态方法 `getProvidedModelList(spec)` 与 `verified(spec, model=None)` 直接基于 `ProviderSpec` 探测／验证；不单独构建或发布 ProviderConfig。 |
| ProviderSpec | name、api_format、gateway、api_key、自述 models 与可选附加 HTTP headers 的不可变 provider 规格，提供 `toJson()`/`fromJson()` | 自包含 `name`；`headers` 冻结为只读映射且 `repr=False`；在 `ProviderConfigBuilder` 中按 `spec.name` 索引，ModelSpec 的 provider 与 api_format 必须与所属 ProviderSpec 一致。 |
| ApiFormat | provider 与模型使用的闭合 API 格式枚举 | 初始仅 `openai` 与 `openai-compatible`；新增格式须随实现版本显式增加，配置不得携带任意字符串。 |
| ModelSpec | provider、api_format、name、efforts、effort、context_window、max_tokens 的不可变模型规格 | `effort=None` 表示能力描述或默认选择；设置 effort 后表示选中的推理强度。可来自 provider 或 HarnessFactory 类方法，最终选中值由 `ProviderConfig` 持有。 |
| AgentContext | 调用方通过 `AgentContext()` 创建并持有的 `PersistContext` 与可编辑 `list[TurnContext]` | 每次 run 由 Harness 临时借用；默认持久化目录直接依赖 `EnvConfigBuilder.HOME_CONTEXTS`，显式目录可覆盖；不保存目录字段，`Agent.close` 不影响实例或文件。 |
| AgentResult | 单次调用的可变记录；`status: Status`，合法子集见 [3.1A](#31a-统一执行状态) | Agent 创建并最终交付；控制流看 `status`，失败说明看 `error`，工具细节见新增的 `ToolCall` 或 `cli_tools`。 |
| Execution | 随 Agent 常驻（`agent.exe`）的无配置进程执行、流式管道、取消、进程组终止和原路径白名单执行边界 | 与 Agent 生命周期同构：构造接收同一 AgentConfig，不持有环境变量等配置状态；提供 `buildCommand` 与 `terminate`，每次 `execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 读取 `cfg.env.workspace`、`cfg.env.paths`、`cfg.env.getEnv()` 并支持单条命令 env 覆盖与流式输出回调；扩展可用 `cancellationRequested()`／`waitForCancellation(timeout=None)` 协作结束自身阻塞；`Agent.close` 时关闭。 |
| Harness | 随 Agent 存续，持有同一 cfg，组合拥有无状态同产品 Serializer，公开 state，可承担多次运行 | 模板方法 `run` 管理生命周期和前置序列化，受保护钩子 `_run` 执行产品协议，在实际输出边界经 Serializer 与 `on_turn` 推出 `TurnContext`；具体 Harness 消费 ExecutionResult 并更新 AgentResult。 |

独立工作直接通过 `AgentContext()` 创建实例；延续同一实例直接再次 run。跨调用恢复可用 `AgentContext.load(id)` 读取 `EnvConfigBuilder.HOME_CONTEXTS`，也可显式传入任意 contexts 目录。同一 Agent 的重叠运行在请求前拒绝；AgentContext 是调用方持有的可编辑对象，公开实例锁 `lock`，Agent 执行时以非阻塞方式获取该锁，拒绝同一上下文被并发占用。

```python
context = AgentContext()
first = coder.run(context, "检查登录流程")
second = coder.run(context, ("按刚才的结论继续修改", ["./src/auth.py"]))
context.save(coder.cfg.env.home_contexts)
```

#### 2.5.2 构造与输入默认值

- `Agent.run`/`stream`/`arun`/`astream(context, prompt)` 接受 `Prompt` 实例或简易输入（`str`、`(content, files)` 二元组或 `(content, files, skills)` 三元组），经 `Prompt.fromInput(prompt)` 规范化为 `Prompt`，先在不修改原 Context 的候选上下文中完成 `context.validate()`、重复 id 检查与 `Serializer.serialize(...)` 前置校验／投影。只有产品实际返回首个有效 `TurnContext` 时，调用方线程才先把本次 `Prompt`、再把该输出 turn 依次追加到 `context.turns`；零输出 turn 的调用不写入 Prompt。稳定 system／project 来源由调用方写入 `context.persist`。
- 调用方把本轮指令组合为 Prompt；上游使用正文、技能名和 SystemContext／ProjectContext／Prompt 直接保存的 Path。
- `AgentContext` 是调用方持有的独立内存对象，不设 base；只有显式调用 `context.save(directory=None)` 才写盘。省略目录时使用 `EnvConfigBuilder.HOME_CONTEXTS`，显式参数始终表示 contexts 目录本身。
- 公共路径入口接受 `str | Path`，用 `isinstance(value, (str, Path))` 校验并转为 Path 后使用；公开配置与上下文路径不做 `expanduser`、`resolve`、`abspath` 或 base 拼接，也不判断相对／绝对，路径形态由调用方负责。
- `AgentConfigBuilder.default()` 从 `EnvConfigBuilder.HOME / "config.json"` 确定 Harness，自动导入其本机默认配置，再应用文件配置；`getProviderList()` 只读取全局文件中的 provider。`load(path)` 不恢复 HOME 系列目录；`build()` 将当时的 `HOME`、`HOME_CONTEXTS`、`HOME_CACHE` 冻结进 EnvConfig。测试或独立配置进程若覆盖目录基线，必须在构建前成组覆盖三个类常量。
- `Agent.run`/`stream`/`arun`/`astream(context, prompt)` 只接收 context 与 prompt，并在开始时创建本次唯一 AgentResult、复位常驻 `agent.exe` 的取消状态。调用方错误在追加 Prompt 前抛出，不改动 context；重叠运行抛 RuntimeError。前置 `Serializer.serialize` 校验／投影始终基于含本次 Prompt 的候选上下文完成：若前置投影失败（例如 `Prompt.files` 缺失、`Prompt.skills` 未注册，或当前上下文对该产品 `UNSUPPORTED`），立即返回 `FAILED` 或 `UNSUPPORTED` 的 `AgentResult`（`added_turn_ids == ()`），**绝不修改或污染 `context.turns`**。前置投影成功后，只有产品实际返回首个有效输出 turn 时，调用方线程才先追加本次 Prompt，再按实际顺序追加输出；运行期失败或取消不删除、不回滚已经追加的 Prompt、Reasoning、Answer 或 ToolCall。若调用结束前没有任何有效输出 turn，则 Prompt 也不进入上下文，`added_turn_ids == ()`，避免把没有模型／网关响应支持的失败请求静默保留为可复用历史。`added_turn_ids` 按 turns 中的稳定 id 精确定位本次增量。AgentResult 不复制这些正文。
- 配置按层校验：Builder 校验四个 env 蓝图输入和三个目录类常量，解析 Factory 并调用 validate；sandbox build 合并 `Factory.getRequiredPaths(env_vals, HOME_CACHE)`，host 不调用该方法。冻结后 Harness 和 exec 只通过 AgentConfig 取得配置。

#### 2.5.3 装配与运行如何连接

Agent 构造时让 Builder 解析 Factory、执行 validate；sandbox 合并 `Factory.getRequiredPaths(env_vals, HOME_CACHE)`，独占物化其中 `owned=True` 的绝对 Agent 私有 cache 子目录并交由 EnvConfig 持有，host 跳过，再构建 AgentConfig。随后原子创建 Harness／Serializer 与常驻 Execution；任一步失败都不得泄露资源。

Agent 的执行逻辑通过 Harness 协调，产品协议由同产品 Serializer／Context 与具体 Harness 处理。工作线程只经队列交付 TurnContext，由调用方线程或事件循环线程追加和产出。异步调用的进程终止与 worker 回收必须卸载到工作线程；重复 `CancelledError` 不得打断同一清理任务，事件循环线程不得同步执行 `process.wait(...)` 或长时间 `worker.join()`。AgentContext 生命周期由调用方管理。

Harness 将运行正文、错误、产物和会话结论写入本次 `AgentResult`；具体 Harness 消费 `execution.execute(...)` 返回的 `ExecutionResult`。`Agent.cancel()` 取消当前活动进程并通过 `exe` 发布供 Harness 和本轮 CliTool 查询的取消信号。已追加轮次在所有终态下保留，保存对话由调用方另行请求。

调用方显式提供 AgentConfigBuilder 和指导内容；Builder 保存当前生效值，产品默认值由执行包提供，调用方可显式覆盖。沙箱不可用时直接失败，不回退到 host 模式。工具选择和扩展由选中实现检查支持。扩展 Harness 的 `_run` 必须把外部子进程交给传入的 `Execution`，并通过 `cancellationRequested()` 或 `waitForCancellation(timeout=None)` 在取消后终止自身其他阻塞工作后返回；否则异步清理会诚实地保持等待，不能承诺 Agent 可立即复用。

#### 2.5.4 调用方边界

调用方选择 harness、模型、工作区、运行模式、环境变量和授权路径，并决定何时创建或复用 AgentContext。AgentRig 不规定调用方的配置来源、任务状态、成果验收或恢复流程。新的执行产品只实现公开 Harness 契约，并由调用方通过 Builder 选择。

### 2.6 接口契约与输入模式

普通调用使用 `with Agent(builder) as agent: agent.run(context, prompt)`（以及 `stream`／`arun`／`astream`），只传 context 与 prompt（支持 `Prompt`、`str`、`(str, files)` 或 `(str, files, skills)`）；路径、模式和模型在构造期由 `cfg` 固定，动态环境变量统一由 `agent.cfg.env` 维护，取消只调用 `Agent.cancel()`。

| 位置 | 输入 | 语义 |
| --- | --- | --- |
| Agent 构造与 `with` | `AgentConfigBuilder`；`__enter__`／`__exit__` | Builder 按 name 解析并校验 Factory；sandbox 合并 `Factory.getRequiredPaths(env_vals, HOME_CACHE)`，host 跳过；build 将 HOME 系列类常量与蓝图输入冻结进 AgentConfig。同一 Factory 创建 Harness／Serializer，Agent 创建常驻 `agent.exe`。 |
| 模型 | `ProviderConfigBuilder.getProvidedModelList`／`verified`（静态）、`HarnessFactory.getProvidedModelList`、`builder.provider.model(value)`、`cfg.provider.model` | provider 与产品 Factory 在构建期提供 ModelSpec；`builder.provider` 接受选中值并随 `AgentConfig.builder` 保留；运行期由 `cfg.provider`（`ProviderConfig`）持有生效单 `spec` 与 `model` |
| 上下文入口 | `AgentContext()`、`defaultDirectory()`、`save(directory=None)`、`load(id, directory=None)`、`listContexts(directory=None)` | 省略目录时使用 `EnvConfigBuilder.HOME_CONTEXTS`；显式目录保持原路径校验语义。AgentContext 公开实例锁 `lock`，Agent 执行与 `fork()` 通过该锁防止并发占用；外部并发编辑或保存由调用方使用同一锁协调。 |
| `run`／`stream`／`arun`／`astream` | `context`、`prompt` | 装载候选上下文并先完成结构校验与 `Serializer.serialize` 前置投影；首个有效输出 turn 到达时，调用方线程先追加 `Prompt`，再按实际执行顺序追加 `Reasoning`、`Answer` 与 `ToolCall`。前置失败／`UNSUPPORTED` 及零输出 turn 的调用不污染 `context.turns`；`run`/`arun` 返回权威 `AgentResult`；`stream`/`astream` 以 Turn 完成级实时产出新增 `TurnContext`，末尾产出同一权威 `AgentResult` |
| 单次调用输入与结果边界 | `context`、`prompt`（`Prompt`／`str`／`(str, files)`／`(str, files, skills)`） | `AgentContext` 不保存环境、取消、执行能力或产品会话字段。任何终态均保留已追加的轮次；零输出时不记录本次 Prompt。`AgentResult` 以 `Status` 表达状态，以 `context_id` 和 `added_turn_ids` 定位新增轮次；流式观测直接复用 `TurnContext`。 |

消息与文件通过 PersistContext、Prompt 或其他 TurnContext 子类进入上下文。AgentContext.validate 检查公共类型、唯一稳定 id、每个 ToolCall 的 call-response 完整性，以及 Compaction 对更早 turn 的引用，不读取文件；除这些引用约束外不限制调用方编辑历史。有效材料的路径存在性和目标产品能否表达当前列表由 Serializer 检查。

调用方按自己的目标解释执行结果，并显式声明其额外路径；产品自身的解释器、可执行文件和包资源由 Factory 声明，不由 exec 按源码位置推断。

根入口导出公共契约时不触发下游加载。Builder build 时才导入 `agentrig.harness`，读取该包 `__all__` 并取得其中明确导出的具体 HarnessFactory；不会扫描私有子模块或按类名猜测产品。默认 name 为 native，其他产品由调用方设置 name。Factory 只创建运行产品，不反向加载下游。下游普通调用只依赖根入口；扩展作者从 harness 包导入抽象工厂与抽象产品合同。

## 3. 类模型与职责

Agent 持有 AgentConfig、当前 Harness 与常驻 Execution（`agent.exe`），调用方直接通过 `AgentContext()` 创建并组织对话。Agent 创建共享 `AgentResult`，具体 Harness 更新它。各层从 utils 依赖公共 `Status`，不反向依赖根包。对象的所有权及依赖见类图。

类图源码：[Agent、Harness 与 Execution 类图](mmds/agent-class-model.mmd)。

类图与生产源码的所有类成员（公开／受保护／私有字段、类常量、方法及非构造魔术方法）保持 100% 零豁免双向一致，由 `tests/test_class_model_parity.py` 强制校验。仅服务于单个方法实现的短 helper、局部 JSON 钩子和临时常量，应当直接内联或写成方法体内部局部函数／局部变量，不得挂成类字段或类方法；也禁止为了凑过测试而把单点实现方法反手塞进类图。

普通配置类与运行类直接使用公开字段 `self.xxx`，不为“防外部重赋值”额外添加 `__setattr__` 拦截、`-_frozen` 标志或纯转发 `@property` 备份槽；文档中的“构建期固定／冻结”指对象构造后不受后续 `Builder`、`EnvConfigBuilder.HOME*` 或配置文件变动影响，且底层容器采用不可变值（`tuple`、`MappingProxyType`、`@dataclass(frozen=True)`）。`AgentConfigBuilder.build()` 是面向调用方的唯一构建编排入口，`AgentConfig(*, harness, provider, env, builder)` 仅作四参数必填的确定性装配构造器，不接受 `builder=None`，也不从运行态子配置反推静态蓝图。

类图用 `+`、`#`、`-` 分别表示 public、protected（子类覆写）与 private；不单设包内可见 `~`。成员默认公开，只有并发、生命周期、不变量维护或模板方法覆写需要才使用 private／protected。方法或属性声明末尾的 `$` 是 Mermaid 的类级（static）标记，本文不再区分 Python `classmethod` 与 `staticmethod`，末尾的 `*` 表示抽象方法。关系中 `..>` 表示依赖，`-->` 表示关联，`*--` 表示组合，`o--` 表示聚合；Agent 到 AgentResult 只使用标为 `«create»` 的依赖，不表示字段、持有或生命周期所有权。

图中实线表示持有引用，虚线表示调用、创建或返回对象。Agent 组合持有 AgentConfig、Factory 创建的 Harness 和常驻 Execution。EnvConfig、ProviderConfig（含单 `spec` 与 `model`）、HarnessConfig 与构建期蓝图快照 `builder` 是 AgentConfig 的组成部分。AgentConfigBuilder 组合三个子 Builder（`env`、`harness`、`provider`）；EnvConfigBuilder 的 HOME 系列是类常量，其余实例输入遵循 callable 规范。根 Builder 仅在 sandbox 合并 `Factory.getRequiredPaths(env_vals, HOME_CACHE)`。AgentContext 组合 PersistContext、聚合 turns，并依赖 EnvConfigBuilder 的默认 contexts 常量；不保存 Builder 或目录字段。其余 TurnContext、结果与产品关系按类图定义。

Agent 直接位于图的顶层。Utils 对应配置值、上下文、`AgentResult` 与 `Status`；Construction 对应 Builder；CliTools 对应 `CliTool` 运行设施与 `CliToolResult` 单轮可变记录；HarnessContracts、OpenCodeProduct、NativeProduct、Exec 分别对应抽象合同、具体产品与执行设施。HarnessConfig 只保存 name/options 纯值；Builder 通过公开 Factory 出口校验，Config 不导入执行类型。ModelSpec 同时表达模型能力和已选 effort。

Builder 拥有无参数全局默认读取（`default`/`getProviderList`）、独立蓝图序列化（`save`/`load`）、Factory 解析与候选校验。上下文持久化由 AgentContext 完成，省略目录时读取 `EnvConfigBuilder.HOME_CONTEXTS`。

### 3.1 调用与完成接口

| 类型／入口 | 接口 | 契约 |
| --- | --- | --- |
| AgentContext | `AgentContext(*, persist=None, turns=None)`、公开 id、revision、persist、可编辑 turns、实例锁 `lock`、`fork()`、`defaultDirectory()`、`save(directory=None)`、`load(id, directory=None)`、`listContexts(directory=None)` | 调用方持有的独立实例；id 自动生成为 Unix 毫秒时间戳加 6 位十六进制随机后缀，revision 初始为 0 并由 load/save 恢复或递增。id/revision 都不是构造参数，也不另设 setter；Context 不含目录状态，公开实例锁供 Agent 执行、`fork()` 与调用方协同使用。默认目录直接取 `EnvConfigBuilder.HOME_CONTEXTS`，显式目录可覆盖；无需活体 Agent，Agent.close 不影响实例或文件。 |
| Agent | 构造参数见 2.6（`Agent(builder, cli_tools=None)`）；`cfg`、`exe`、`__enter__`/`__exit__`、`copyWorkspace(destination)`、`run`/`stream`/`arun`/`astream`、`tokenUsage`、`cancel()`、`close()` | 持有 AgentConfig、Factory 创建的 Harness、常驻 Execution（`exe`）及可选 `CliTool` 映射（`-_cli_tools`）与临时 socket 目录（`-_cli_socket_dir`），不另持 Factory、EnvConfig、ProviderConfig、ModelSpec 或 AgentResult，不兼任上下文文件仓库。支持 `with Agent(builder, cli_tools=...) as agent:`；若传入 `cli_tools`，先核验 `Factory.canExecuteCommands(builder)`（未授权命令执行直接报错），在 `/tmp` 下创建 `0700` 短路径独占 socket 目录，在内部克隆蓝图将 `agentrig/clits/` 加入 `PATH` 头部、配置 `AGENTRIG_TOOL` 入口及内部通信环境变量，并在 `sandbox` 下合并 `agentrig/clits/`（只读，含 `AGENTRIG_TOOL`、`client.py` 与 `agentrig-cli-tools/SKILL.md`）、`/bin/sh`、Python 只读依赖与可写 socket 目录后构建冻结 cfg（`cfg.builder` 仍保持调用方原始纯净蓝图）；串行调用，每次调用复位取消标记，在已授权目录下为各工具执行 `tool.start(socket_path)` 启动本轮子线程，并在候选上下文副本的 `SystemContext.skills` 自动注入 `"agentrig-cli-tools"` skill 目录（不原地修改调用方 `AgentContext`），首个有效输出到达时由调用方线程先追加 `Prompt` 再追加并产出该 `TurnContext`，零输出时不写入 Prompt，末尾对各工具执行 `tool.stop()` 回收子线程并将返回的 `CliToolResult` 映射写入权威 `AgentResult.cli_tools` 后产出；`close` 按 Harness → `exe` → 清理 `-_cli_socket_dir` → `cfg` 顺序统一释放自有资源。 |
| AgentResult | `status: Status`、`text`、`error`、`artifacts`、`cli_tools`、`complete`、`started`、`context_id`、`added_turn_ids`、`turns` 及公开更新方法 | Agent 创建并最终交付，Harness 和调用链更新同一实例。`complete` 等价于 `status is Status.SUCCEEDED`；`turns` 等于 `len(added_turn_ids)`；`cli_tools` 保存各服务返回的原记录，`tool.fetch(result)` 按工具名取出。具体 Prompt、Reasoning、Answer 与 ToolCall 在 `AgentContext.turns` 中查询。 |
| 普通构造入口 | `Agent(builder, cli_tools=None)` | 调用方提供 Builder 与可选的单个或一组 `CliTool` 实例；Agent 负责校验、冻结配置并创建运行产品与可选工具服务线程 |

`Status` 与 `JsonValue` 定义于 `agentrig.utils.misc`，属于 Utils 的通用类型。应用通过根入口导入 `Status`，类型注解可从 `agentrig.utils` 导入 `JsonValue`。构造与组合规则见第 2.6 节。调用方自行判断成果是否满足目标。

这些入口是 Python 包内的本地调用。取消是 Agent 常驻 `exe` 上的本地进程控制，不写入 context；执行观察通过 `stream`/`astream` 按产品交付时机直接接收新增 `TurnContext` 与末尾 `AgentResult`，不设第二套平行事件类。OpenCode 在 export 后交付，不保证运行期间实时可见。远程执行需要另行设计序列化、取消与服务生命周期，不在当前范围。

### 3.1A 统一执行状态

`Status` 是 utils 定义、根包公开的闭合 `IntEnum`。采用成功为零、其余为非零的返回码惯例；非零值的排列是本项目约定，不表示严重程度、优先级或执行顺序。它描述**一项有明确边界的操作**，各结果类型验证自己的合法子集。判断状态必须显式比较枚举成员，不能用真假值判断。`HarnessState` 仍独立描述 Harness 对象生命周期。

| 成员 | `.value` | 含义 |
| --- | --- | --- |
| `SUCCEEDED` | `0` | 已达到该操作自己的正常完成条件。 |
| `FAILED` | `1` | 准备、实际执行、协议核验或契约要求的资源回收失败。 |
| `CANCELLED` | `2` | 外部取消生效，使该操作终止或未启动；不是从负退出码推测出来的状态。 |
| `TIMEOUT` | `3` | 仅用于设有明确期限且由该期限触发中止的有界操作。Agent 会话没有总超时。 |
| `REJECTED` | `4` | 明确的准入或授权规则拒绝了该操作，未执行它。调用者违反 Python API 前置条件仍抛异常。 |
| `UNSUPPORTED` | `5` | 所选产品无法无损表达输入或执行所需能力。缺少本应可用的安装或运行依赖是故障。 |
| `PENDING` | `6` | 记录已创建，尚未进入该操作的执行阶段。 |
| `RUNNING` | `7` | 已进入执行阶段，尚未裁定结论。停止接收新请求但仍在处理在途请求也可处于此态。 |

除 `PENDING`、`RUNNING` 外均为终态。以下转换描述库的写入责任；调用方持有的可变记录可以自行编辑。`CliToolResult` 还可在显式清理重试时更新：已解决的清理失败不永久锁定结果。非阻塞取消返回的是当前记录，服务线程尚未退出时仍可累积已进入回调的结果；`stop()` 等待收尾后才取得完成的记录。

| 对象 | 合法子集、转换与终态条件 |
| --- | --- |
| `AgentResult` | `PENDING → RUNNING` 在前置投影通过、进入产品执行时发生（`started=True`）；`PENDING → FAILED / CANCELLED / REJECTED / UNSUPPORTED` 用于未进入产品执行即结束；`RUNNING → SUCCEEDED / FAILED / CANCELLED / UNSUPPORTED`。`REJECTED` 只用于产品明确拒绝会话准入、尚未执行的情境；同一 Agent／Context 重入、参数错误或构造权限校验仍按既有 API 抛异常。`SUCCEEDED` 要求产品会话确实正常完成且必要收尾成功；协议不完整或必需子操作超时属于 `FAILED`，保留安全诊断。模型正文中的拒绝或答案是否满足业务目标，不由公共层裁定执行失败；产品报告的协议错误仍按真实终态处理。业务工具失败若已作为反馈交付且会话恢复，不决定整轮失败。 |
| `ExecutionResult` | 只在返回时构造：`SUCCEEDED / FAILED / CANCELLED / REJECTED / TIMEOUT`。正常退出 0 且执行设施无故障才是 `SUCCEEDED`。自然非零退出（含外部信号导致的负退出码）、启动／管道／回调／回收故障为 `FAILED`；明确的预启动执行策略拒绝为 `REJECTED`，不启动进程。沙箱后端缺失或后端实际启动后失败为 `FAILED`。所有终态均保留已观察到的真实 `returncode`（严格 `int`，未启动或未取得则为 `None`）和已有输出；`REJECTED` 的 `returncode` 必为 `None`。 |
| `ToolCall` | 构造或译出时即为完整 call-response 对，仅允许六个终态。按已知原生响应、准入或执行事实选状态：工具完成为 `SUCCEEDED`，工具或协议实际失败为 `FAILED`；授权拒绝为 `REJECTED`，能力不支持为 `UNSUPPORTED`；确认取消或有界工具操作超时才用 `CANCELLED` 或 `TIMEOUT`。未完成、缺少响应的调用不构造成 `ToolCall`。Serializer 不得猜测原因；目标产品不能无损重放该终态时，投影报 `UNSUPPORTED`。 |
| `CliToolResult` | `PENDING → RUNNING`（服务启动成功）或 `PENDING → FAILED`（启动故障，`start` 回滚后抛异常）；服务正常收尾为 `SUCCEEDED`，包括零提交、全部提交被拒及可单独反馈的回调异常。`stop(cancel=True)` 只发布取消请求并返回，仍在执行时保持 `RUNNING`；线程退出且回收完成后为 `CANCELLED`。首次默认 `stop()` 交付服务及清理结论，失败为 `FAILED`。后续显式 `stop()` 表示恢复或清理重试，资源全部释放后可改为 `SUCCEEDED` 或 `CANCELLED`，清除已解决的清理错误；真实服务故障诊断及历史提交拒收保留，已交付的 Agent 会话失败结论不回改。成功后再次停止保持同一记录；开始下一轮才创建新记录。 |

- **结果优先级**：命令的独立故障（包括已确认的自然非零退出）优先；由本库取消／超时终止所产生的退出码只记事实，不改写终止原因。取消和超时由最先触发中止的原因决定；同一裁定点两者同时成立时取取消。迟到的取消不改写已完成的命令或工具响应。ToolCall 保留对应操作的结论，不继承会话终态；独立的工具故障优先于取消或超时，未执行的准入／能力拒绝依据实际导致未执行的检查记录。
- **诊断字段**：命令只有自然非零退出且无设施故障时，`FAILED` 的 `error` 为 `None`，由 `returncode` 解释；启动、隔离、管道、回调或回收故障必须带非空 `error`，即便也有非零码。命令的 `REJECTED / TIMEOUT` 带非空 `error`，`SUCCEEDED / CANCELLED` 的 `error` 为 `None`。CliTool 的请求、服务与清理错误统一写入 `errors`。
- **Agent 最终裁定**：Harness 在共享记录上写入候选会话结论；Agent 在交付前合并输出检查、工具收尾与取消，优先级为实际失败（含必需服务清理失败）→ 已裁定的准入拒绝或能力不支持 → 生效的取消 → 成功。转换只在交付前允许按该优先级修正，不允许回到 `PENDING`／`RUNNING`。会话的 `FAILED / REJECTED / UNSUPPORTED` 须有非空 `error`，收尾故障追加诊断而不替换已有说明；其余状态的 `error` 为 `None`。
- **类型与序列化**：Python 构造与比较使用 `Status` 成员，状态参数须为枚举实例。ToolCall JSON 使用成员名的小写形式，如 `succeeded`、`timeout`；`fromJson` 按该对象的合法状态集合显式解码。整数 `.value` 表达枚举编号，JSON 字符串表达持久化状态名称。

### 3.2 Harness 通信契约

| 操作／属性 | 契约 |
| --- | --- |
| `HarnessConfig.name`／`options` | 产品选择和自由 JSON 选项的纯值；未配置全局默认时默认 name 为 native。Config 不引用 Factory。Builder build 时从 harness 包 `__all__` 中解析 `name` 相同的唯一 HarnessFactory 具体子类；缺失或重名失败。 |
| `HarnessFactory.validate(builder)` | 公开类方法，由每个具体 Factory 完整核实安装、可执行性、provider、模型、options 与产品固定规则（含非交互拒绝 `"ask"` 与 `model.effort` 诚实 Fail-Closed 校验）。其 docstring 必须说明所需配置；错误准确列出已提供和缺失字段名，不泄露字段值。不得修改 Builder。 |
| `HarnessFactory.default(builder)` | 公开抽象类方法，由 `acb.harness.default(target=None)` 委托调用。同步写入自身 `harness.name`，直接读取宿主机当前环境（`os.environ`，不消费 `builder.env.env_vals()`）下该产品本机安装的真实默认配置，遵循 ACB 统一覆盖语义允许覆盖 `harness.options`、`provider.model` 与 `provider.providers`（禁止改写 `env`）；无本机配置时明确警告或写入确定性安全默认，不静默伪造模型或凭据。 |
| `HarnessFactory.getProvidedModelList()` | 构建期无参类方法；直接读取宿主机本机安装或配置提供的 ModelSpec（不接收 `env_vals`，不创建运行产品，不访问 AgentConfig 子配置）。Provider 网关模型由 ProviderConfigBuilder 静态方法负责。 |
| `HarnessFactory.getHarnessOptions()` | 返回可合并到 HarnessConfig.options 的独立 JSON 映射，或以 None 明确表示不支持调用方所需的本机命令能力；它不授予工具权限。 |
| `HarnessFactory.canExecuteCommands(builder)` | 类方法，核验当前 Builder 的产品选项是否已实际授予命令执行能力（如 Native 的 `allowedTools` 含 `run_command`、OpenCode 的 `permissions` 放行 `bash`）；基类默认返回 `False`。构造 `Agent(builder, cli_tools=...)` 时用于 fail-closed 拦截。 |
| `HarnessFactory.getRequiredPaths(env_vals, home_cache)` | 无副作用类方法，只在 sandbox build 调用；输入是显式环境和 Builder 的 HOME_CACHE，返回产品所需 `RequiredPath` 值。Builder 与调用方 paths 合并、去重并拒绝权限或所有权冲突；`owned=True` 路径以独占创建验证其尚不存在、无符号链接且实际位于 cache 下。基类公共方法 `getPosixRuntimePaths(executable)` 统一提供 POSIX 可执行文件真实目标、加载器／共享库、DNS 与 CA 候选。 |
| `HarnessFactory.createHarness(config)` | 原子创建同产品无状态 Serializer 和 Harness，并建立组合关系；失败不得返回或泄露半构造对象。Factory 不进入 Config，也不由 Agent 长期持有。 |
| `HarnessSerializer.serialize(context, workspace) -> HarnessContext` | 无状态投影。以 `workspace`（运行期为 `cfg.env.workspace`）为相对路径基点，经受保护基类方法 `#_readFile(path, workspace)` 与 `#_resolveSkills(skills, workspace, names=None)` 读取调用方显式写入 `AgentContext` 的文件与技能引用（未注册技能名或文件缺失／非普通文件一律失败关闭），把 AgentContext 完整投影成同产品 Context；OpenCodeSerializer 产生 OpenCodeContext，NativeSerializer 产生 NativeContext。Serializer 在宿主侧代表调用方工作，不受沙箱子进程白名单拦截。 |
| `HarnessSerializer.deserialize(source) -> list[TurnContext]` | 无状态翻译产品原生结构，不直接写 `AgentContext.turns`（由 `Agent` 在调用方线程统一追加）。长生命周期 Context 可通过消费标识只返回本次新增项；一次性响应 Context 则完整翻译自身内容。具体 Harness 在原生输出实际可用时调用该方法并经 `on_turn` 推出结果。 |
| `HarnessSerializer.tokenUsage(context, unit)` | 统计该产品实际投影后的上下文；run 与 Agent.tokenUsage 复用同一 Serializer 规则。产品内置提示、工具和原生历史无法准确纳入时返回 None，不用通用估算冒充实际值。 |
| `Harness.state` | 公开生命周期状态：READY、RUNNING、CLOSING（关闭失败可重试）、CLOSED、FAULTED（不可恢复故障）。该值与 Harness 生命周期一致，不保存执行正文或任务结果。 |
| `Harness.run(execution, context, result, on_turn=None) -> AgentResult` | 公开模板方法入口。按 `serialize(context, cfg.env.workspace)` → `_run(execution, HarnessContext, result, on_turn)` → 终态校验的顺序管理一次运行；更新并返回传入的同一 AgentResult，不跨 run 保存 execution/context/result，也不假设具体 Context 具有统一游标。 |
| `Harness._run(execution, context, result, on_turn=None) -> AgentResult` | 受保护抽象钩子，由具体 Harness 实现。消费同产品 `HarnessContext`，在实际输出边界译出 turn，并按会话实际完成态更新 `AgentResult.status`，交 Agent 合并收尾结论。 |
| `Harness.close()` | 结束 Harness 自身生命周期；运行中拒绝，释放失败进入可重试的 CLOSING，不可恢复故障进入 FAULTED，全部成功后幂等。Serializer 无状态、无需关闭。 |
| `ModelSpec.format() -> str` | ModelSpec 负责把自身渲染为稳定展示字符串；模型显示不是 Harness 职责。 |

模型与工具循环负责工具调度并直接记录 AgentResult。单次版本探测、HTTP、导入导出或回收可使用确定性超时，Agent 会话无总超时。sandbox 产品资源由 `Factory.getRequiredPaths(env_vals, HOME_CACHE)` 声明并在 build 并入白名单；Execution 不在运行期扩大。host 不调用沙箱路径发现或校验。

跨产品命令能力只通过解析出的 Factory.getHarnessOptions() 查询；None 明确表示不支持，空映射表示无需额外选项。调用方需要该能力时必须处理不支持结果；工具授权不由该返回值表达。

### 3.2.1 静态配置管理和模型取得

AgentConfigBuilder 组合三个子 Builder。EnvConfigBuilder 的公开类常量 `HOME`、`HOME_CONTEXTS`、`HOME_CACHE` 是进程级目录基线，不是可持久化实例输入；workspace、paths、env_vals、mode 继续使用 callable 与私有存储。build 校验三常量的路径关系，在 sandbox 合并 Factory required paths，将三目录与运行态装入 EnvConfig，同时克隆当前 Builder 快照挂到 `AgentConfig.builder`。`AgentConfigBuilder(source)` 复制来源 Builder（或 `source.builder`）的全部实例蓝图字段，不复制来源 Config 的目录值。

静态配置读取与持久化区分 `EnvConfigBuilder.HOME/config.json` 与独立 Builder 蓝图文件，主要公开入口如下：

- `AgentConfigBuilder.default()`：委托 `readHomeConfig()`，按 Harness 默认导入、文件选项与 provider、文件 model 的顺序装配；无参数，失败不创建文件。
- `AgentConfigBuilder.getProviderList()`：从同一文件只返回 provider，不解析 `default_*`；无参数。
- `builder.save(path)`：原子保存实例蓝图；env 仅含 workspace／paths／env_vals／mode，不含 HOME 系列。
- `AgentConfigBuilder.load(path) -> AgentConfigBuilder`：从调用方显式指定的文件路径 `path`（必填 `str | Path`，非空，拒绝符号链接与目录）读取并严格解析 Builder 蓝图 JSON（拒绝重复键、非标准 JSON 常量、未知或缺失顶层键及非法字段类型），无损恢复含全部静态字段（`env`、`harness`、`provider`、`model`）的 `AgentConfigBuilder`。

`agentrig.utils.misc.Json` 是无字段、无需关闭的公共 JSON 媒介，并从包根入口导出。静态方法 `Json.loads(text, *, jsonc=False) -> JsonValue` 接受 `str`，返回完整 JSON 值，非法文本抛出 `ValueError`，非字符串输入抛出 `TypeError`。`Json.decode(text, index=0) -> (value, end)` 从指定位置解析一个严格 JSON 值并返回结束游标，供产品解析混合记录流；完整文本解析复用同一严格解码规则。两者均拒绝任意层级的重复键、`NaN`、`Infinity`、`-Infinity` 和浮点转换后溢出为非有限数的值。仅 `loads` 显式启用 `jsonc=True` 时才接受字符串外的行／块注释与非空容器尾逗号；注释属于空白，不得拼接 token，字符串内容不受影响。

`Json.readFile(path, *, jsonc=False)` 检查路径类型、空路径、符号链接及非普通文件，按 UTF-8 读取并调用 `loads`。`Json.writeFile(path, value)` 严格编码 JSON（禁止非有限数），以 UTF-8、0600 权限、同目录临时文件、fsync 和单文件原子替换写入，失败清理临时文件。路径接受 `str | Path`，不隐式展开或重定位。目录业务权限、配置合并、schema、上下文 ID 与 revision 等领域规则仍归调用者。原 Builder 的 `parseJsonFile/writeJsonFile` 与 Native 的 `parseStrictJson` 删除，调用方直接使用 `Json`，不保留转发壳。

Builder 委托 `Json.readFile/writeFile` 完成通用文件操作。`readHomeConfig()`／`writeHomeConfig()` 唯一拥有 `HOME/config.json` 的 schema 与持久化流程，`default()` 委托 `readHomeConfig()`；`scripts/config.py` 通过 Builder 编辑和保存配置，原始文件展示通过 `Json.readFile` 读取。`getProviderList()` 只解析 HOME 文件的顶层字段与 `provider_config`，不解析 `default_*` 的值。两类配置中的 provider 数组均直接通过 `ProviderSpec.fromJson()`／`toJson()` 往返。

`save(path)` 只校验蓝图结构；完整产品校验由 validate/build 完成。`HOME_CACHE` 可承载可重建提示和产品临时材料，内容不参与配置裁决；build 独占创建 owned 产品目录，产品在运行前重建被外部删除的 owned 目录，并在 finally 清理本次材料。

`HarnessConfigBuilder.name(value)` 同时接受产品名 `str` 或 `agentrig.harness.__all__` 导出的具体 `HarnessFactory` 子类（统一存为产品名纯值 `_name`）；有效产品变化时原子清空当前 `options`，同名保留，非法输入不改变状态。`HarnessConfigBuilder.default(target=None) -> AgentConfigBuilder` 接受产品名、具体 Factory 类或省略（使用当前 `_name`），按 Factory.name 核验唯一导出 Factory，并在候选 Builder 上委托 `Factory.default(builder)`；候选必须把 name 同步为 Factory.name，并遵循 ACB 统一的覆盖语义，允许覆盖 `options`、`model` 与 `provider`（`env` 只能读取不能改写）。仅成功时提交这些受控字段，失败或越权修改不改变原 Builder。不调用时保持现有行为不变。

ProviderConfigBuilder 通过 `providers(value)`（私有 `-_providers`，支持 `Mapping[str, ProviderSpec]` 与 `Sequence[ProviderSpec]`）管理 provider 草稿，并提供两个构建期静态方法。`ProviderConfigBuilder.getProvidedModelList(spec, try_efforts=False) -> tuple[ModelSpec, ...]` 直接接收已校验的 `ProviderSpec` 访问标准 `GET <gateway>/models`；默认 `try_efforts=False` 仅返回模型身份（`efforts=()`），结果不写入旁路缓存。当显式传入 `try_efforts=True` 时，额外对每个模型做零推理成本的尽力探测（向对应接口发送非法哨兵 effort 值，若网关在 400／422 校验错误中明确列出支持值则解析填入 `efforts`，探测失败、无枚举或返回非校验响应时静默保持 `efforts=()`，绝不阻断发现）。`ProviderConfigBuilder.verified(spec, model=None) -> bool` 检查给定 `ProviderSpec` 可达；提供 model 时只核实 provider、api_format、name 的远端身份存在，不验证 effort 能力或传输支持。ModelSpec 自身要求所选 effort 属于自述 efforts，具体 Factory 校验能否传输。目标可达但模型身份不存在返回 false；参数、网络、认证或响应格式错误抛出错误，不把自述模型当成远端已经验证。

HarnessFactory 的 `getProvidedModelList() -> tuple[ModelSpec, ...]` 是无实例的类方法，只返回该产品或安装配置提供的模型。ProviderConfigBuilder 和 Factory 返回相同的 ModelSpec 值类型；配置维护者可以比较、展示并选择这些结果。两侧同名候选不能只按 name 合并，至少核对 provider、api_format 与能力字段。Factory 方法不接收 ProviderConfig、EnvConfig 或 AgentConfig，不替 provider 发起网关发现。

### 3.2.2 CliTool 工具通道与结构化反馈契约

`CliTool` 面向“CLI 工具调用”范式，使调用方无需依赖特定产品的 MCP 或私有 Function Calling 扩展，即可向任意具备命令执行能力的 Harness 暴露带严格 JSON Schema 校验与宿主侧 Python 回调的命令行工具。`CliTool` 属于运行期构造对象（含用户子类与回调），**绝不进入静态可序列化的 `AgentConfigBuilder`**，而是作为可选参数传入 `Agent(builder, cli_tools=...)`（接受单个 `CliTool` 或 `Sequence[CliTool]`，拒绝重名）。

- **`CliTool(ABC)`（导出于 `agentrig`，定义于 `agentrig/clits/clits.py`）**
  - 抽象静态类属性：`name: str`（合法标识符 `^[A-Za-z][A-Za-z0-9_-]*$`）与非空 `desc: str`（基类只声明类型注解、不给默认值，由 `__init_subclass__` 在具体子类定义期强制校验，缺失或非法直接抛出 `TypeError`，中间抽象子类不受拦截）。
  - 抽象实例方法 `schema() -> Mapping[str, object]`：返回纯标准库核心子集 JSON Schema 字典（保留为实例方法，以便节点上的 `"validator"` 回调可直接访问实例上下文）；构造期立即校验结构合法性，仅接受文档化的严格核心子集（`type`、`properties`、`required`、`additionalProperties`、`items`、`enum`、`const`、`minimum`、`maximum`、`minLength`、`maxLength`、`minItems`、`maxItems`、`description`、`title`）以及可选的扩展关键字 `validator`（接收当前字段值并返回 `bool` 的回调，可写可不写；返回 `True` 通过、`False` 失败，返回非 `bool` 按 fail-closed 失败，抛出 `ValueError` 则保留自定义拒绝原因），遇到不支持的关键字 fail-closed 报错。向外暴露 Schema 时自动递归剔除 `validator`，只输出纯净标准 JSON Schema。
  - 可覆写实例钩子 `hookQuery() -> str | Mapping | None`：模型无参调用 `AGENTRIG_TOOL <name>`（且 stdin 为空）时由本轮服务子线程调用。默认实现返回 `{"name": self.name, "desc": self.desc, "schema": <剥离 validator 后的纯 JSON Schema>}`；子类可覆写（也可调用 `super().hookQuery()` 扩展）以返回动态说明、当前状态或候选信息。无参查询不计入 `CliToolResult.calls`；若覆写实现抛异常，则记录到 `errors` 并向客户端返回非零退出码，不击垮服务线程。
  - 可覆写实例钩子 `hookReply(data) -> str | Mapping | None`：仅当模型提交的 JSON 通过 Schema 与全部节点 `validator` 校验后，由本轮服务子线程调用。默认实现返回 `{"accepted": True}` 表示已收到并记录；子类可按需覆写（也可调用 `super().hookReply(data)` 扩展），返回值（字符串或 JSON 对象）会直接回显给薄客户端作为模型反馈。若 `hookReply` 抛出 `ValueError`，视作业务拒绝并把错误回传给模型（非零退出码，不写入 `answers`）；其他异常记为内部错误并安全返回非零退出码，不击垮服务线程。
  - 类方法 `fetch(result: AgentResult) -> CliToolResult`：按 `cls.name` 取得同一轮的原记录，未启动该工具时抛 `KeyError`。支持 `MyTool.fetch(result)` 与 `tool.fetch(result)`。
  - `start(socket_path: Path) -> None`：清除当前结果引用并创建新记录，复位取消信号、绑定套接字并启动服务线程；启动后记录为 `RUNNING`。旧结果仍归调用方，不清空其内容。上轮尚未退出或仍有资源未释放时拒绝启动。启动失败清理已创建资源并抛异常，不增加返回值或取消查询参数。
  - `stop(cancel=False) -> CliToolResult`：幂等。默认停止接收新请求，等待在途处理和回调退出并清理资源，返回本轮同一记录；已成功停止时直接返回该记录。清理失败写入 `errors` 并置 `FAILED`，再次调用可重试；成功后清除已解决的清理诊断并恢复为相应的成功或取消结果。没有启动记录时抛 `RuntimeError`。
  - `stop(cancel=True)`：只发布内部取消请求并停止继续受理，立即返回当前记录，不执行 `join()`、不等待回调或资源回收。可以在另一线程的正常 `stop()` 等待期间调用，也可重复调用。服务线程在 IPC 等待和进入回调前检查取消，已进入的回调完成后自行退出和清理；需要等待完成时再调用默认 `stop()`。已完成轮次不因迟到的取消改判。
- **`CliToolResult`（普通可变类，导出于 `agentrig`，定义于 `agentrig/clits/clits.py`）**
  - `CliToolResult(name)` 从非空 `name: str`、`status = Status.PENDING`、`calls = 0`、`answers: list[JsonValue] = []`、`errors: list[str] = []` 开始；每个实例独立分配列表，无 `toJson()`。
  - 服务线程直接更新 `calls`、`answers`、`errors` 和服务结论，起停与清理重试直接更新同一记录；不提供逐项包装方法。识别已受理的 `reply` 后、校验 payload 前计数，查询不计数；`hookReply` 正常返回即记录原始答案，回显和传输失败不抹去受理事实。客户端本地拒绝或服务关闭前尚未受理的提交不计数。
  - 非阻塞取消返回当前记录，不承诺内容已停止变化；默认 `stop()` 返回前等待线程退出。调用方等待收尾后再编辑记录，库不与调用方并发修改。新轮不改写旧轮；显式清理重试可以更新旧轮的状态和清理诊断，但不清除提交时发生的业务拒收。普通记录类只构造独立且有效的初始记录，不增加状态机包装接口。

CliTool 服务端用 `Json.loads` 严格解析 IPC 帧文本和提交的 JSON 文本，仍自行校验帧结构、Schema 和回调结果。独立薄客户端只检查提交文本的大小与 UTF-8 编码并原样转发，严格解析与拒收计数统一由服务端承担。

**按轮起停边界：**

- `start()` 与默认 `stop()` 由生命周期拥有者串行调用，不支持同一工具并发服务多个 Agent。`stop(cancel=True)` 是允许并发的信号投递，不成为第二个清理执行者；它可以打断正常排空进入下一回调的流程，但不会强杀正在执行的回调。
- `CliTool` 仍仅持有 `_socket`、`_thread`、`_result`、`_cancel_requested`。在途连接、路径和本轮清理诊断的临时信息归所属方法的局部变量，不增加字段、锁、清理凭据或公开查询接口。Agent 只通过 `start`／`stop` 协作，不直接读写工具私有句柄和事件。
- 服务线程退出前释放在途连接及服务资源；首次默认 `stop()` 等待并取得该次结论，即使线程已自行退出也不跳过首次失败交付。后续显式 `stop()` 完成恢复或重试剩余清理，成功可更新原记录状态。释放失败保留现有句柄；绑定路径从仍持有的 socket 取得，不另存路径字段。已解决的清理错误移除，业务提交及服务故障诊断保留。仅有清理错误的轮次在重试成功后 `errors` 为空。成功停止后再次调用任一种 `stop` 都返回同一对象，不重新处理请求。
- Agent 仅管理自己实际启动的工具。取消时先对本轮所有已启动工具调用非阻塞 `stop(cancel=True)`，再等待收尾；正常收尾开始后也继续投递后到的取消。默认 `stop()` 在后台完成等待，不能阻塞事件循环。最终经 `setCliTools` 交付原记录；资源清理尚失败时禁止新轮，`close()` 重试后按当前结果决定是否继续释放。不得另存结果或清理凭据，也不能以删除目录代替工具资源回收。挂载工具在所属 Agent 关闭前不转交其他 Agent。
- **包内固定薄客户端与 Skill 注入（`agentrig/clits/`）**
  - 目录布局固定且位置无关、零动态代码生成：
    - `agentrig/clits/clits.py`：`CliTool` 与 `CliToolResult`；
    - `agentrig/clits/client.py`：固定纯标准库 IPC 转发客户端，按第 1 个参数 `<name>` 连接 `<socket_dir>/<name>.sock`；
    - `agentrig/clits/AGENTRIG_TOOL`：固定 2 行 `#!/bin/sh` 薄可执行入口（转发至当前 `sys.executable -I client.py "$@"`），使 OpenCode（bash 下 `AGENTRIG_TOOL <name> '<json>'`）与 Native（`run_command` 下 `argv: ["AGENTRIG_TOOL", "<name>", "<json>"]`）均无需 shell 展开或 `$` 即可直接调用，同时设置 `AGENTRIG_TOOL` 环境变量指向该入口以兼容 `"$AGENTRIG_TOOL"` 写法；
    - `agentrig/clits/agentrig-cli-tools/SKILL.md`：以标准 Skill 目录形式分发的通用使用说明。
  - 薄客户端命令行约定：
    - `AGENTRIG_TOOL <name>`（无 JSON 参数且 stdin 为空）：触发对应工具的 `hookQuery()`，将结果输出到 stdout 并返回 `0`；
    - `AGENTRIG_TOOL <name> '<json>'`、`AGENTRIG_TOOL <name> --file <path>` 或通过 `stdin` 管道传入 JSON：严格解析 JSON（拒绝重复键与非有限数），经 Schema、`validator` 与 `hookReply(data)` 处理后回显反馈并退出 `0`；校验或业务拒绝时打印明确错误信息至 stderr 并返回非零退出码；
    - 缺失工具名或 `<name>` 未注册时，打印明确错误并列出当前已注册工具名，返回非零退出码。
  - 沙箱与 Skill 衔接：`Agent(builder, cli_tools=...)` 先校验 `Factory.canExecuteCommands(builder)`（未授权命令执行直接抛出 `ValueError`），在 `/tmp` 下创建 `0700` 短路径独占目录（避开 Linux `AF_UNIX` 108 字节上限），将 `agentrig/clits/` 置于运行环境 `PATH` 头部并设置 `AGENTRIG_TOOL` 与内部通信环境变量；在 `sandbox` 模式下自动合并 `agentrig/clits/`（只读，涵盖入口、客户端与 Skill 目录）、`/bin/sh`、Python 只读运行依赖与可写 socket 目录（`agent.cfg.builder` 仍保持调用方原始纯净蓝图）。
  - Skill 自动注入：每次 `Agent` 运行（及 `tokenUsage` 统计）时，在候选上下文副本的 `PersistContext.system.skills` 注入 `"agentrig-cli-tools": (cue, <agentrig/clits/agentrig-cli-tools 目录 Path>)`（`cue` 列出已挂载工具的名称、`desc` 与 `AGENTRIG_TOOL <name>` / `AGENTRIG_TOOL <name> '<json>'` 快捷示例；若调用方已注册同名 `"agentrig-cli-tools"` skill 则 fail-closed 报错；绝不原地修改调用方持有的 `AgentContext.persist`）。
  - 沙箱覆盖薄客户端等经 `Execution` 启动的子进程。`validator` 与 Python 钩子在宿主线程中以应用权限运行，路径与业务授权由调用方验证。

ModelSpec 一类两用：provider 或 Factory 发现得到的规格以 `effort=None` 描述能力，`efforts` 列出可选推理强度；配置维护者选择强度后得到新的 ModelSpec，`effort` 必须属于 `efforts`。context_window、max_tokens 等能力字段随同规格保留。AgentConfigBuilder 接受选中的 ModelSpec 并构建 AgentConfig；AgentConfig 是其运行期唯一所有者。一次发现或验证只证明该次调用的结果，运行时网关随后变化仍按实际执行失败处理，不引入 stale 标志或第二份配置状态。

## 4. 指导、来源与上下文

### 4.1 来源和内容的归属

| 内容 | 所有者 | 协调方式 |
| --- | --- | --- |
| 本次任务与调用方指导 | 调用方 | 作为显式消息和来源提供；执行包不解释调用方字段 |
| 通用运行指导与上游工具使用提示 | 对应的上游实现 | 若需要正文，以同包资源提供并记录来源；不依赖下游提示词目录 |
| 技能发现与项目约定 | 技能提供方、项目与配置维护者 | SystemContext.skills 以 name 索引 `(cue, path)`；ProjectContext 保存正文和文件，不同产品的装载方式由 Serializer 决定 |
| 多轮对话内容 | 调用方持有的 AgentContext | 用户、模型与工具往返按序写入正文；产品原生会话只服务本次 Harness.run 的投影 |
| 原生模型基础提示、原生工具说明 | 对应 harness 产品 | 由具体实现按其原生机制交付，并记录已知的追加与替换限制 |
| 外部文件和证据 | 调用方显式选择 | ProjectContext.files 保存稳定文件，Prompt.files 保存当前轮文件；由宿主侧 Serializer 代表调用方读取投影，不受沙箱子进程白名单限制（白名单仅约束 Agent 子进程与工具行为） |
| 工具执行限制 | 调用方策略与 exec 机制 | exec 执行文件访问与进程隔离约束，工具执行遵守资源授权 |

AgentContext 组合 persist 与调用方可编辑的 turns，不承载 environment、cancellation、requiredCapabilities、资源索引或产品会话。具体 HarnessSerializer 按产品机制和 workspace 把 persist 与有序 TurnContext 列表投影为产品上下文，再把新增 turn 反序列化回来。运行输出与终态写入 Agent 创建的 AgentResult，不由 AgentContext 承载 observer。

### 4.2 上下文类型与约束

| 类型 | 字段／职责 |
| --- | --- |
| AgentContext | 自动生成的公开 id、由持久化操作维护的公开 revision、persist、`list[TurnContext]` 与公开实例锁 `lock`（`threading.Lock`）；组合 persist、聚合 turns。id/revision 不作为构造输入，turns 可使用普通列表操作任意编辑；`Agent` 执行与 `fork()` 均以非阻塞方式获取 `context.lock`，禁止同一上下文同时被多个运行中的 `Agent` 占用，调用方也可共用 `context.lock` 协调外部编辑或保存；`fork()` 返回全新 id、`revision=0`、深拷贝的 persist/turns 与独立 `lock`，`__copy__` 与 `__deepcopy__` 直接委托 `fork()`。Context 不建立外部资源索引，也不拥有路径指向的文件。 |
| PersistContext | 常驻上下文，组合必需的 SystemContext 和 ProjectContext。SystemContext 保存 meta、tools 及 `Mapping[str, tuple[str, Path]]` 类型的 skills；ProjectContext 保存 `list[str]` texts 与 `list[Path]` files，两者构造时默认均为空列表 `[]`，不隐式注入 `AGENTS.md` 或 `CLAUDE.md`。 |
| TurnContext | 抽象 turn，只有稳定 id 和文档转换合同。Prompt、Reasoning、Answer、ToolCall 都是其子类；一次 run 通常从一个 Prompt 开始，并可按实际执行经过任意数量的 Reasoning、Answer 与 ToolCall。AgentContext 不用额外 run 对象包裹这些元素。 |
| Prompt／Reasoning／Answer | Prompt 保存本次 `content`、`list[Path]` `files` 与本轮引用技能名列表 `list[str]` `skills`；Reasoning 以 ReasoningState 的 full／summary／unavailable 区分产品实际公开的推理正文、摘要或不可用占位；Answer 保存模型可见正文，不隐含“最终答案”语义。 |
| ToolCall | 抽象且完整的 call-response 对，持有协议 `call_id`、[终态 `Status`](#31a-统一执行状态) 和可选 `error`。标准子类为 **8 个**：`ReadToolCall`、`WriteToolCall`、`EditToolCall`、`GrepToolCall`、`GlobToolCall`、`BashToolCall`、`WebFetchToolCall`、`SubagentToolCall`；调用参数与响应结果直接作为具体子类字段。`CustomToolCall` 以 `harness_name` 和工具 `name` 标识产品专属工具，并用 Mapping 保存无法归一的调用／响应；不保存 Harness 类型。有效持久化项不允许悬空 call。 |
| 标准工具模板 | `read` 统一 `path`／`offset`／`limit` 与 `content`／`truncated`；`write` 统一 `path`／`content` 与 `existed`／`output`；`edit` 每项直接保存 `path`／`line`／`before`／`after`，同一产品调用的多项以相同 `call_id` 归组；`grep` 统一 `pattern`／`path`／`include` 与结构化 `matches`／`truncated`；`glob` 统一 `pattern`／`path` 与 `matches`／`truncated`；`bash` 统一 `command`／`workdir`／`input` 与 `exit_code`／`stdout`／`stderr`（约定 `input=None` 表示无 stdin，空串 `""` 在跨产品投影中与无 stdin 等价，非空 `input` 或非空 `stderr` 由不支持对应通道的产品诚实报 `UNSUPPORTED`）；`webfetch` 统一 `url`／`format` 与 `content`／`content_type`／`truncated`；`subagent` 采用轻量扁平模型保存 `agent_type`／`description`／`prompt`／`output`／`task_id`。Serializer 应优先映射标准子类，确实无法无损归一时才使用 CustomToolCall。 |
| HarnessSerializer／HarnessContext | 每个 Harness 组合持有同产品 Serializer。`serialize` 接收 `AgentContext` 和 `workspace`（运行期为 `cfg.env.workspace`），投影 `persist`、`turns` 及 `Prompt.files`/`skills` 为 `OpenCodeContext` 或 `NativeContext`；`_run` 只消费该产品 Context；`deserialize(source) -> list[TurnContext]` 把产品原生结构译出为 `Reasoning`／`Answer`／`ToolCall`。OpenCodeContext 通过消费标识支持增量调用；NativeContext 只是 OpenAI-compatible messages 投影，不保存消费游标。 |

Path 字段只记录调用方给出的路径形态，不携 digest、size 或隐式 base。相对 skill／project／Prompt 文件由 Serializer 在宿主侧经 `#_readFile` / `#_resolveSkills` 以 `cfg.env.workspace` 为基点解释；绝对路径保持原形。`Prompt.skills` 中的技能名必须存在于 `persist.system.skills` 中（未注册技能名在 `serialize` 时失败关闭）；产品有原生槽位时优先写入原生槽位，无原生槽位时由对应 Serializer 确定性地将已解析的文件路径与技能引用拼接进本轮投影文本。`ProjectContext.files` 与 `Prompt.files` 中的每一项均由调用方显式提供，缺失、非普通文件或产品无法表达时一律明确失败。`EnvConfig.workspace`／`paths` 白名单只约束 Agent 运行期子进程与工具的宿主访问权限，不拦截宿主侧 Serializer 读取调用方显式交给它的材料。

AgentContext.validate() 只维护公共类型、稳定 id 和 ToolCall 对内完整性，不读盘检查文件，也不判断产品可表达性。用户可以构造目标产品无法表达的 turn 顺序，所选 Serializer 必须在 serialize 前明确拒绝，不能静默改序、删项或降级成伪造文本。

AgentContext 不设 base。调用方直接创建并编辑 persist 和 turns。列表编辑可以暂时产生不完整状态；`context.save(directory=None)`、tokenUsage 和 run 在边界重新校验结构，Serializer 再校验文件和产品投影。

`agent.tokenUsage(context, unit="tokens") -> int | None` 复用所选 Serializer 规则。上下文持久化通过 `save(directory=None)`、`load(id, directory=None)` 与 `listContexts(directory=None)` 完成；省略目录时读取 `EnvConfigBuilder.HOME_CONTEXTS`，显式目录可传 `cfg.env.home_contexts` 或任意 contexts 目录。run 不自动保存；revision 冲突检测、0700/0600 与原子替换规则保持不变，调用方可配合公开 `context.lock` 协调外部并发编辑或保存。需要从同一段历史分叉出独立分支并行运行时，调用 `context.fork()` 生成新 id 与 `revision=0` 的独立副本。

### 4.3 调用方内容边界

调用方决定本次指令如何形成，并把稳定的 system／project 来源写入 AgentContext.persist。Agent 与 Harness 只消费显式 `Prompt(content, files, skills)` 和当前 turn 列表，不解释指令背后的领域阶段。

调用方在写入 Path 前负责来源选择与授权；Serializer 检查实际文件和产品可表达性。正文、工具结构或显式来源无效时在请求前报错。

AgentRig 不规定 startup 模板、引用格式、阶段转换或任务提交协议；这些概念不进入公共 Context。执行包只处理调用方交付的正文、Path 和结构化 turn。

## 5. 模型、系统工具与执行环境

### 5.1 两种 harness 的协作位置

```mermaid
sequenceDiagram
    participant D as 调用方
    participant A as Agent
    participant Q as AgentResult
    participant S as HarnessSerializer
    participant R as Harness
    participant P as HarnessContext
    participant X as Execution (agent.exe)
    participant O as OpenCode 原生执行
    participant M as Native 模型 HTTP 请求子进程
    participant T as 工具命令进程
    D->>A: run / stream / arun / astream(context, prompt)
    A->>Q: 创建本次唯一运行记录
    A->>A: Prompt.fromInput(prompt) 并构造只读候选快照 (不改 context.turns)
    A->>X: resetCancellation()
    A->>R: run(exe, candidate, result, on_turn=...)
    R->>R: 校验状态、上下文与运行条件
    R->>S: serialize(candidate, cfg.env.workspace)
    alt 前置投影失败或不支持
        R->>Q: 记录 FAILED／UNSUPPORTED (context.turns 保持不变)
    else 前置投影通过
        S-->>R: OpenCodeContext／NativeContext
        R->>Q: markRunning()
        R->>R: _run(exe, HarnessContext, result, on_turn)
        alt OpenCodeHarness
            R->>X: execute(opencode import, bounded timeout, env=overlay)
            X-->>R: ExecutionResult
            R->>X: execute(opencode run --format json ..., env=overlay, on_stdout=逐行回调)
            X->>O: 原生模型与工具往返
            loop 运行期间逐行接收 NDJSON (Step / Part 完成级)
                O-->>X: flush 一行 JSON
                X-->>R: on_stdout(line)
                R->>P: 按 messageID 归入 OpenCodeContext.document
            end
            O-->>X: 退出状态
            X-->>R: ExecutionResult
            opt 权威导出（取消后也尝试有界收尾）
                R->>X: execute(opencode export, bounded timeout, env=overlay)
                X-->>R: ExecutionResult
                R->>P: 合并校验完整会话与 finish 终态
                R->>S: deserialize(OpenCodeContext) 分类回答与压缩记录
                S-->>R: 已核验的有效前缀 list[TurnContext]
                R-->>A: on_turn(turn) 经队列交调用方线程
                A->>A: 首个有效输出前先追加 Prompt，再追加 turn
                A-->>D: yield turn
            end
        else NativeHarness
            loop 按模型响应继续，直到结束、取消或失败
                R->>X: execute(HTTP worker argv, request JSON)
                X->>M: POST /chat/completions（通过 stdin 传入请求数据）
                M-->>X: HTTP 响应
                X-->>R: ExecutionResult
                R->>R: 校验 choice、content、tool_calls 与响应结束原因
                R->>P: 构造单次 assistant 响应 NativeContext
                R->>S: deserialize(NativeContext) [译出 Reasoning / Answer]
                S-->>R: 新增 list[TurnContext]
                R-->>A: on_turn(turn) 推出
                opt 工具请求
                    R->>R: 校验 allowedTools 与 argv／input
                    R->>X: execute(argv, stdin=input)
                    X->>T: 在工作区按已授权权限执行命令
                    T-->>X: stdout／stderr／returncode
                    X-->>R: ExecutionResult
                    R->>P: 构造 assistant call + tool result 响应 NativeContext
                    R->>S: deserialize(NativeContext) [译出完整 ToolCall]
                    S-->>R: 新增 list[TurnContext]
                    R-->>A: on_turn(turn) 推出
                end
            end
        end
        R->>Q: 按会话真实完成态记录候选 Status
    end
    R-->>A: 返回同一个 AgentResult
    A->>Q: 裁定收尾后的 Status；记录 context id、增量 ids 和取得的 CLI 工具记录
    A-->>D: 返回或在流末尾 yield 同一权威 AgentResult
    D->>D: 解释执行结果并决定后续动作
```

OpenCodeSerializer 与 NativeSerializer 各自无状态地产生同产品 Context；Harness 在实际输出边界译出新增 turn，由 Agent 在调用方线程或事件循环线程追加并产出。OpenCodeContext 持有会话和消费标识；NativeContext 表示一次请求或响应投影。`ExecutionResult` 只描述一条命令，Harness 按实际会话结果更新共享 `AgentResult`；Agent 合并收尾后交付。

### 5.2 系统工具的最小职责

系统工具需要明确可调用名称、说明、参数约束、实际执行与反馈。模型提出调用后，由调度端检查名称与参数并执行，实际结果再回到模型历史。工具定义描述可调用能力，执行结果同时进入模型历史（`ToolCall`）和本次 AgentResult；产品私有事件不形成另一套公共事件协议。

NativeHarness 只提供 `run_command`：

- `allowedTools` 默认空；没有授权时请求中不发送工具定义，模型即使请求也不会执行。
- 工具参数只接受 `argv`（非空数组，`argv[0]` 非空，后续字符串可为空，所有项不含 NUL）和 `input`（字符串）；不接受 cwd、环境或其他字段。
- 单次模型响应可以包含多个合法工具请求；Native 按响应顺序执行，并把每个完整 call-response 对依次写入公共 Context。后续序列化使用协议合法的顺序 assistant/tool 对，不要求恢复原生 assistant message 内的分组。
- 命令在 `cfg.env.workspace` 执行，使用已校验的 `argv` 和 `input`，调用 `Execution.execute(argv, stdin=input)` 且不传总 timeout；不经过 shell，不允许工具自行扩大资源范围。
- 未授权、未知或参数无效的调用不启动进程，分别反馈 `REJECTED`、`UNSUPPORTED`、`FAILED`。命令自然非零退出是 `FAILED` 的工具结果（保留退出码和输出），可由模型处理后继续；实际取消或无法继续执行的基础设施故障停止会话。命令成功也不代表会话成功。
- 工具反馈进入模型历史，只有显式允许的工具才出现在请求定义中。OpenCode 的工具协议由原生产品定义，Native 的工具协议由 NativeHarness 定义。

Native 的模型响应、工具请求、工具结果和 HTTP 请求数据仅在具体实现内部处理。模型请求和 `run_command` 都通过 Execution 执行；sandbox 由后端按 `cfg.env.paths` 原路径白名单落实隔离，host 用于显式选择的可信本地开发，不提供隔离。HTTP 请求子进程的 API key 只从 `cfg.provider.spec` 读取并写入 stdin 请求，不进入该子进程的环境变量。

### 5.3 exec 的独立接口

| 类型 | 字段／操作 |
| --- | --- |
| EnvConfig | build 时冻结 `EnvConfigBuilder.HOME`／`HOME_CONTEXTS`／`HOME_CACHE` 为实例 `home`／`home_contexts`／`home_cache`，并只保存运行态 `workspace`、`owns_workspace`、`paths`、`owned_paths`、`mode`、`getEnv()` 及线程安全更新方法（`setEnv`／`updateEnv`／`unsetEnv`）与 `close()`／`__del__()`。静态蓝图输入留在 `AgentConfig.builder.env` 中，三个目录不进入蓝图 JSON。 |
| Execution | 构造接收 AgentConfig，与 Agent 生命周期同构（暴露为 `agent.exe`），**不持有任何环境变量或配置状态**；提供 `buildCommand` 与 `terminate`，每次 `execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 实时读取 `cfg.env.workspace`／`paths`／`getEnv()`（叠加单条命令 `env` 覆盖），支持边读管道边触发 `on_stdout`/`on_stderr` 回调；提供 `cancel()`、`resetCancellation()`、`cancellationRequested()`、`waitForCancellation(timeout=None)` 与 `close()`；同一实例拒绝重叠命令。 |
| ExecutionResult | 一条命令的不可变 `status: Status`、`returncode`、`stdout`、`stderr`、`error`；完成条件、合法子集和退出码约束见 [3.1A](#31a-统一执行状态)。 |

公共路径入口接受 `str | Path`，按 `isinstance(value, (str, Path))` 校验后使用 `Path(value)`。相对路径、绝对路径与 `~` 均保留调用方给定的形态。

`cfg.env.workspace` 是唯一工作目录（未提供静态 workspace 时在构造时自动创建临时目录并置 `owns_workspace=True`），在 sandbox 中天然可读写。`cfg.env.paths` 按原路径授予额外权限：`(Path("/config/model.json"), False)` 授予单文件只读权限，`(Path("/data/out"), True)` 授予目录读写权限；`cfg.env.owned_paths` 只列出 Factory 以 `RequiredPath(..., owned=True)` 声明并由 EnvConfig 独占管理的目录。**本项目只做原路径白名单隔离，不做虚拟映射**；exec 不建立 source→target 映射，不创建隐藏 HOME／TMP／context／session 目录，也不隐式开放父目录。host 使用宿主访问权限。

`EnvConfig` 内部持有一份带锁的运行期可变环境变量表 `-_env_vals`（`sandbox` 模式从蓝图 `env_vals` 初始化，`host` 模式从当前进程环境副本叠上蓝图 `env_vals` 初始化，绝不修改宿主 `os.environ`），即使底层 `bwrap` 按单次子进程启动，常驻环境状态也跨 `execute` 与 `run` 持续保留。调用方通过 `agent.cfg.env.setEnv`／`updateEnv`／`unsetEnv` 动态调整该常驻环境，`Execution` 每次调用时从 `cfg.env.getEnv()` 读取最新快照，单条命令还可通过 `exe.execute(..., env=...)` 做不污染常驻环境的局部覆盖。`EnvConfig.mode` 只能是 `host` 或 `sandbox`。

`Agent.copyWorkspace(destination)` 将 Agent 自有临时工作区（`owns_workspace=True` 时的 `workspace`）的整棵文件树复制到指定位置。使用调用方的工作区或尚无临时工作区时，该方法发出警告并返回。

执行隔离采用显式白名单：调用方声明额外材料；sandbox build 调用 `Factory.getRequiredPaths(env_vals, HOME_CACHE)` 合并产品与 POSIX 依赖，host 跳过。`home`／`home_contexts` 不自动授权，Factory 只能用 RequiredPath 为每个 Agent 精确声明需要的 cache 子目录及所有权。冻结后 Harness 与 Execution 不再增加路径；重建同一 owned 原路径不扩大授权。

### 5.4 配置对象与单次执行的生命周期

```mermaid
stateDiagram-v2
    state "工作设置、Harness 与 Execution 已就绪" as Ready
    state "本次输入与上下文校验" as Preparing
    state "本次 Harness 运行" as Running
    state "关闭未完成，可重试" as Closing
    state "已关闭" as Closed
    [*] --> Ready: 构造校验、创建 Harness 与常驻 Execution 成功
    Ready --> Preparing: run / stream / arun / astream
    Preparing --> Ready: 输入、来源或规则校验失败
    Preparing --> Running: 装载 context，复位 Execution 取消标记
    Running --> Ready: 单轮收尾完成，结果可交付
    Running --> Closing: CLI 工具清理未完成，结果为 FAILED
    Ready --> Closing: close 或 with 退出开始释放
    Closing --> Closing: 释放失败；close 重试
    Closing --> Closed: Harness、Execution 与自有资源全部释放
    Closed --> Closed: close 幂等
```

`Agent(builder)` 构造成功后持有冻结 cfg、Harness 与常驻 Execution。单次执行在取得 Agent 运行锁后同时非阻塞获取 `context.lock`（占用中立即抛出 `RuntimeError`），收尾时一并释放。工作线程只发布完成 turn；同步流阻塞等待队列，异步流由 thread-safe 通知驱动，不轮询。异步流取消或提前关闭时，进程终止和 worker join 通过工作线程执行，事件循环继续排空 turn；重复 `CancelledError` 只记录待重抛，不取消同一清理任务。清理完成后释放 `context.lock` 与 Agent 锁并传播取消。同步 cancel/stream 语义不变。

关闭流表示主动放弃结果：收尾保留 turns 并释放锁，但不产出最终 `AgentResult`。若需要权威的 cancelled／failed 结果，应调用 `agent.cancel()` 并继续消费到流末的 `AgentResult`；`closing`／`aclosing` 用于有意放弃结果的提前退出。

临时工作区、Agent 私有 cache 授权目录与常驻 `exe` 跨调用保留。调用方可在关闭前用 `copyWorkspace(destination)` 导出内容。`Agent.close()` 依次关闭 Harness、常驻 `exe`、重试自有 CLI 轮次、删除 Agent 独占 socket 目录并调用 `cfg.close()`；调用方的工作区、上下文和文件保留。释放失败抛出错误并保留未释放资源与关闭进度，禁止新的调用；再次 `close()` 继续释放剩余资源。全部成功后幂等。

`Execution._process_lock` 使用可识别当前线程持有关系的 `RLock`，覆盖一次命令执行及其回调、管道回收。其他线程调用 `close()` 等待该执行完成；输出回调在执行线程内同步关闭自身会产生自等待，因此必须立即抛 `RuntimeError`，不得删除仍在使用的资源。回调可以请求取消，实际关闭由调用方在回调返回后完成。此限制不增加运行状态字段。

直接调用 `builder.build()` 的调用方拥有返回的 `AgentConfig`，须调用 `cfg.close()` 或使用 `with builder.build() as cfg:` 确定性释放其自有临时工作区和 Agent 私有 cache 目录。`AgentConfig.close()` 成功后幂等，关闭后自有临时工作区的 `cfg.env.workspace` 置为 `None`；释放失败保留资源与可重试状态。上下文管理器退出时调用 close，不吞异常，已关闭配置（`cfg.env._closed == True`）不能再次进入。`Agent(builder)` 内部构建的配置由 Agent 独占生命周期，调用方不得单独关闭 `agent.cfg`；构造回滚和正常关闭均由 Agent 调用该配置的公开 close。

## 6. 两个实现与会话边界

### 6.1 OpenCode：原生接入

调用方把 `harness="opencode"` 写入 Builder；build 从 harness 包 `__all__` 解析 OpenCodeHarnessFactory，由其 validate(builder) 核实静态产品配置并冻结 AgentConfig，再由 createHarness(config) 原子创建 OpenCodeSerializer 与 OpenCodeHarness。构建前，ProviderConfigBuilder 从配置网关发现 provider 模型；调用方在受信任 host 配置阶段可显式调用 OpenCodeHarnessFactory.getProvidedModelList()，它运行有界的 `opencode models --verbose`，从 provider、AI SDK adapter、variants、context limit 与 output limit 映射 ModelSpec。初始映射只接受 `@ai-sdk/openai` → ApiFormat.OPENAI 与 `@ai-sdk/openai-compatible` → ApiFormat.OPENAI_COMPATIBLE，其他 adapter 候选被跳过，不影响同一目录中可表示模型的发现。sandbox Builder 的 default/validate 不直接启动产品进程：本机模型发现跳过，版本探测延后到 Harness 使用 `Execution` 的运行阶段。选中的 ModelSpec 随 AgentConfig 固定，effort 映射为 `--variant`。workspace、paths 与 env_vals 来自应用运行输入。已核验 OpenCode 1.19.4 CLI；其他版本及 HTTP／SDK 接入另行验证。

OpenCodeHarnessFactory.validate(builder) 检查可执行文件、provider／模型、options、effort 与非交互权限。host 构建期执行有界版本探测；sandbox 不启动产品进程，版本探测由每次 OpenCodeHarness 运行经 Execution 完成，因运行态 PATH 可变而不缓存。`default(builder)` 与无参 `getProvidedModelList()` 均属于宿主侧本机安装发现，只读取宿主机 `os.environ`（如 `OPENCODE_CONFIG`、`XDG_CONFIG_HOME`、`HOME`、`PATH`），不读取也不受 `builder.env.env_vals()` 影响（`builder.env.env_vals()` 仅服务于 Agent 运行期子进程环境）；`sandbox` 模式下 `default(builder)` 仍跳过启动外部 `opencode` 进程做模型发现。`getRequiredPaths(env_vals, home_cache)` 只在 sandbox 调用，以 RequiredPath 声明可执行文件及真实目标文件、共享库与加载器、DNS、OpenSSL 编译期及发行版 CA 路径、显式配置／数据库，以及每个 Agent 唯一的 owned 可写 `home_cache / "opencode" / "agent-*"`；不读取宿主 `SSL_CERT_FILE`／`SSL_CERT_DIR` 等 os.environ，也不授权可执行目标父目录或共享的 OpenCode cache 根。host 不执行数据库目录等沙箱专用检查。

| 设置 | 原生含义 |
| --- | --- |
| provider 名 | map key；配置了 provider 时，当前模型 provider 必须是其中一个 provider 名 |
| provider.api_format | `openai` 映射 OpenCode `@ai-sdk/openai`，`openai-compatible` 映射 `@ai-sdk/openai-compatible`；ProviderConfigBuilder 也用同一枚举发现和验证模型 |
| provider.gateway | 映射为 OPENCODE_CONFIG_CONTENT 的 `provider.<provider>.options.baseURL` |
| provider.api_key | 映射为同一 provider 的 `apiKey`；不读取 ambient environment 或 auth 文件 |
| provider.models / ModelSpec | 自包含投影到 `OPENCODE_CONFIG_CONTENT.provider.<provider>.models`，含 `name`、可选 `limit` 与支持的推理强度 variants，不依赖宿主机 catalog |
| OPENCODE_CONFIG、OPENCODE_DB | 作为应用运行环境提供；不写入 Agent 配置 |
| workspace、paths、env_vals | 来自应用运行输入；sandbox 资源边界也来自运行输入 |

provider 条目提供 api_format、gateway、api_key 与自述 ModelSpec；OpenCodeHarness 只通过 AgentConfig 使用当前模型所属 provider 的值组织本次 `OPENCODE_CONFIG_CONTENT`（除 `npm`、`baseURL`／`apiKey` 外，还必须把该 provider 下声明及当前选中的 `ModelSpec` 投影至 `provider.<provider>.models`），并通过 `Execution.execute(..., env=...)` 仅向本次 `opencode` 命令传入，不写入常驻环境变量。provider 网关候选由 ProviderConfigBuilder 静态方法取得，OpenCode 自有候选由 Factory 类方法取得；运行 Harness 不承担配置发现或缓存职责。

ModelSpec 不保存任意原生 variant 正文。显式 provider overlay 只把 `none`、`minimal`、`low`、`medium`、`high`、`xhigh`、`max` 重建为 `{"reasoningEffort": effort}`，其他 effort 失败关闭；未配置 provider 时，Factory 自 OpenCode 原生 catalog 取得的 effort 由 `--variant` 交给产品按原生配置解析。

OpenCodeSerializer 以 `cfg.env.workspace` 投影有效上下文。sandbox 下 Factory 为每个 Agent 冻结唯一的绝对 owned `cfg.env.home_cache / "opencode" / "agent-*"` 精确授权，OpenCodeHarness 直接从 `cfg.env.owned_paths` 取得该目录；若外部清理删除它则在运行前按同一路径重建，若存在上次未清理材料则失败关闭，绝不从调用方 grants 反向猜测。Harness 在其中创建本次 `run-*` 临时目录；guidance、import 文件以及命令级 HOME／XDG／TMP 全部无条件指向该运行目录，import/run/export 共用，并在 finally 尽力删除而不让 warning 策略覆盖会话终态。host 保留宿主 HOME／XDG 产品语义，仅将 AgentRig 自身临时材料移到 home_cache。两种模式均不在用户 workspace 创建 `opencode-guidance-*` 或 `opencode-context-*`。NDJSON 作为观测证据缓存，权威 export 核验后分类译出，时机及压缩规则见第 2.5 节。

比较采用 JSON 结构相等：数值按 JSON number 类别比较，布尔值与数字区分。后续 part 或 message 非法时，先增量译出有效前缀到 context 和 `AgentResult.text`，再报告失败。标准 ToolCall 按可表达的语义请求与结果归一，不要求重建 OpenCode 展示型 title 或已知 UI metadata；例如 1.19.4 的 `write.metadata.exists` 映射到 `WriteToolCall.existed`，webfetch 的 content type 从 `"<url> (<content-type>)"` title 取得，task 的 `metadata.sessionId` 映射到 `SubagentToolCall.task_id`。`bash.timeout`、`edit.replaceAll=true`、task 续跑参数、失败结果中的部分输出、未知 state／metadata 扩展及顶层 metadata 等无法由标准类型无损表达时，使用 CustomToolCall 保留原始值。

主要命令为 `opencode import <context-file>`、`opencode run --format json --thinking --auto --dir <workspace> --session <sessionID>` 与 `opencode export <sessionID>`；本轮消息经 stdin 原样传入。产品选项可增加 `--agent`，模型增加 `--model`，选中 `effort` 映射 `--variant`。版本探测和导入／导出等操作可设有界 timeout，模型会话不设总 timeout。必要命令自然非零退出、顶层 `error`、非法 JSON、必要的会话导出失败或会话未正常到达完成态，均归入会话 `Status.FAILED`。中间工具失败后恢复并到达普通回答的 `info.finish == "stop"` 可正常完成，压缩摘要不冒充最终回答。

V1 permissions 为 allow／deny 字符串或原生对象（1.19.4 CLI 不接受 V2 action/resource/effect 数组）。**本包为纯非交互执行环境：OpenCode `default()` 将导入的本机权限规则中的所有 `"ask"`（包括嵌套命令／路径规则）转换为 `"allow"`；没有本机权限声明时采用 OpenCode 的允许默认值。导入结果强制将 `question` 设为 `"deny"`。运行使用原生 `run --auto` 自动应答主会话及本轮新建子会话中剩余的审批请求，不等待人类操作。** 调用方随后直接配置的 `"ask"` 仍在 `validate()` 拒绝。未经过默认导入且未提供 `permissions` 的 Builder 仍采用 `"deny"`；映射仅在缺少 `*` 时前置 `{"*": "deny"}` 兜底，显式规则顺序保持不变。运行投影将最终生效的 `question` 权限置为 `"deny"`，写入顶层和所选 agent，并将拒绝规则及其后续允许例外写入原生会话，防止宿主规则重新打开已禁止的操作；`question` 拒绝始终最后生效。配置校验检查结构；运行检查核验版本、权限与环境。模型服务自身请求超时由原生配置处理，本接入不自动重试。

默认导入读取本机全局 JSON／JSONC 文件及显式 `OPENCODE_CONFIG`，对这些配置来源显式调用 `Json.loads(text, jsonc=True)`；文件发现、顶层对象检查、配置合并及权限解释仍由 OpenCodeHarnessFactory 负责。不承诺静态复现 OpenCode 的项目、托管配置及变量／文件引用解析。OpenCode 1.19.4 新建 `task` 子会话继承父会话的拒绝规则与 `external_directory` 规则，普通允许例外不保证继承；可能因此比主会话更受限。历史中的旧 `task_id` 不构成跨运行恢复保证：产品复用旧子会话时不会重新应用本轮权限，也不保证纳入本轮 `--auto` 的审批跟踪范围。

具体产品接受显式设置、路径、资源和环境；下游应用把自身配置转换后写入 Builder，产品选择由 Builder 解析 Factory。OpenCode 版本限定的调查材料见 `docs/research/`。

OpenCodeSerializer 按 AgentContext.turns 的当前列表顺序投影；某个 TurnContext 无法被产品无损表达时明确失败。一次运行成功、失败或取消后，已译出／导出的新增 Reasoning、Answer 和完整 ToolCall 按原生顺序保留，不只保留最终文本；无法无损重放为标准子类的工具使用 `CustomToolCall`。OpenCode 原生数据库是运行设施，不取代调用方持有的 AgentContext。

### 6.2 Native harness：最小 OpenAI-compatible 实现

NativeHarnessFactory 是 name 为 native 的具体抽象工厂，独立 Builder 在未配置全局默认时默认选择它；Factory 原子创建 NativeSerializer 与 NativeHarness。NativeSerializer 把 AgentContext 投影为只含 OpenAI-compatible messages 的 NativeContext；NativeHarness 复用公共运行生命周期和 exec，处理非流式 chat completions 与工具往返，并把每次 assistant 或 tool 响应包装为一次性 NativeContext，调用 `deserialize(native_context)` 经 `on_turn` 推出 turn。共享 AgentResult 由整条调用链直接更新。

NativeHarnessFactory.validate(builder) 核实 provider、模型、options、effort、解释器和 transport。sandbox 下 `getRequiredPaths(env_vals, home_cache)` 复用基类 POSIX 依赖发现并补充 Python 标准库、包目录和 transport；host 不调用 required paths。gateway、api_key、模型和 options 的既有契约不变：

Native 的有界 HTTP worker 和 OpenCode 的版本探测在超时或非零退出时，将可安全报告的超时／退出码事实保留在 `AgentResult.error`；不暴露 stderr 或原始响应。

| 设置 | 契约 |
| --- | --- |
| provider | 必需；`builder.provider.providers()` 中必须存在当前 `ModelSpec.provider` 指定的条目，并由 `build()` 解析进 `cfg.provider.spec`。gateway 必须是绝对 HTTP／HTTPS URL，不能含用户信息、查询、片段或控制字符；请求地址追加 `/chat/completions`。 |
| provider.api_format | 必须是 `openai-compatible`；`openai` 及未知格式在静态校验时拒绝。 |
| provider.api_key | 必填字符串，作为 HTTP bearer token；不从 environment、config_file 或宿主外部 auth 读取。 |
| 解释器 | 固定使用当前 `sys.executable`；sandbox 依赖由 `NativeHarnessFactory.getRequiredPaths(env_vals, home_cache)` 声明。 |
| workspace、paths、env_vals | 来自应用构建输入；运行期动态环境变量通过 `agent.cfg.env`（`setEnv`／`updateEnv`／`unsetEnv`）维护。 |
| requestTimeout、allowedTools | 从 `HarnessConfig.options` 读取；未配置时默认 60 秒单次 HTTP 超时和空工具授权。`requestTimeout` 只约束单次 HTTP 请求，`allowedTools` 是显式授权的工具名列表。 |

模型请求只支持非流式 OpenAI-compatible chat completions。NativeSerializer 从 AgentContext 生成 NativeContext，其唯一字段 `messages` 是可发包的 API-format 投影；它不保存 AgentContext 影子、边界或消费游标。NativeHarness 在单次运行内维护请求 messages，并把每次响应所需的原生消息交给 NativeSerializer 反投影。响应缺少完整 choice、合法 finish reason 或工具调用结构时直接失败，不自动重试；推理字段同时兼容 `reasoning_content` 与 `reasoning`，非空 `refusal` 明确按模型拒答失败（保留拒答说明），非空旧版 `function_call` 明确报不支持字段，其余无害扩展元数据（如 `annotations`、`provider_specific_fields`、`tool_calls[].index` 等）宽容忽略。无 tool_calls 的最终响应必须有非空白 content；带一个或多个合法 tool calls 的中间轮 content=None 合法，工具结果按请求顺序进入后续请求并作为完整 ToolCall 译出。

Native 直接使用 `Json.loads`；工具参数的对象约束、响应结构校验及错误处理仍由 Native 产品负责。协议失败仍返回 failed；响应中可独立验证的 assistant 推理和文本会被译出并保留，格式错误或无法验证的工具调用绝不执行。

HTTP 传输模块为 `agentrig/harness/native/transport.py`，只使用标准库，由常驻 `agent.exe` 作为 `python -I` 子进程启动；请求数据经 stdin 传入，stdout 只返回一个 JSON 结果，HTTP 错误不回显响应体或认证头。模型请求和 `run_command` 始终通过同一个 Execution 执行：sandbox 按 `cfg.env.paths` 原路径白名单实施隔离（不做虚拟映射），host 用于显式选择的可信本地开发，不提供隔离。

NativeHarness 只从冻结的 EnvConfig 取得工作范围；sandbox build 合并 Python 与 POSIX 依赖，host 不执行白名单发现或校验。冻结后 Harness 和 exec 不再扩大路径。

Harness 从调用方持有的 AgentContext 读取历史；对话保存由调用方显式调用 `context.save(directory=None)`，Native 不建立公共产品会话字段。

已保存供 Native 使用的 provider 设置时，按以下方式运行。`paths` 只需包含调用方自己的任务材料或客户端路径，Native 自身的解释器、依赖及传输模块路径由 `build()` 自动合并进 `cfg.env.paths`。

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, ProviderConfigBuilder

builder = AgentConfigBuilder.default().harness.name("native")
builder.env.workspace(Path("/project")).env.paths(paths).env.mode("sandbox")
spec = builder.provider.providers()["my-provider"]
models = ProviderConfigBuilder.getProvidedModelList(spec)
builder.provider.model(models[0])
with Agent(builder) as agent:
    result = agent.run(AgentContext(), "检查项目并报告结果")
```

OpenCode 同样从 `cfg.provider.spec` 读取 gateway／api_key 并自行组织自包含原生配置：

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, ProviderConfigBuilder

builder = AgentConfigBuilder.default().harness.name("opencode")
builder.env.workspace(Path("/project"))
spec = builder.provider.providers()["my-provider"]
models = ProviderConfigBuilder.getProvidedModelList(spec)
builder.provider.model(models[0])
with Agent(builder) as agent:
    result = agent.run(AgentContext(), "检查项目并报告结果")
```

`builder.harness.name(value)`、options 和 harness.default 保持现有语义。provider 配置通过 `AgentConfigBuilder.default()`、`getProviderList()`、`load(path)` 或来源 AgentConfig 取得。目录基线来自 EnvConfigBuilder 三个类常量，不在 Builder 实例链中设置。

### 6.3 上下文连续性

AgentContext 承载 persist 和 turn 历史；跨进程加载调用 `AgentContext.load(id, directory=None)`。OpenCode 与 Native 都不向公共 Context 增加产品定位字段。

`AgentContext.save(directory=None)`／`load(id, directory=None)`／`listContexts(directory=None)` 只管理托管上下文；省略目录时使用 HOME_CONTEXTS，不表示调用方任务状态。

## 7. 边界与扩展点

上游执行包的责任边界如下：

- `agentrig` 包包含 agent、harness、exec 三个职责分区，包内执行依赖为 agent → harness → exec；Builder 在 build 时导入 harness 包的公开 Factory 集合，不扫描私有子模块。
- `Agent(builder)` 持有所选 Harness 与常驻 `Execution`（`agent.exe`），支持 `with` 上下文管理与 `run`／`stream`／`arun`／`astream`；调用方通过 `AgentContext()` 提供消息、指导与材料。
- 指令与上下文来源由调用方通过公开接口交付。
- Harness 只通过 AgentConfig 取得配置和资源，组合拥有同产品 Serializer；exec 只处理显式声明的路径与资源。
- 未指定 workspace 时创建 Agent 临时工作区；调用方声明额外材料，sandbox 产品资源由 `Factory.getRequiredPaths(env_vals, HOME_CACHE)` 自动合并，host 跳过。
- Native 产品由 NativeHarnessFactory 创建 NativeHarness／NativeSerializer，提供非流式 OpenAI-compatible 请求和 run_command，历史由调用方 context 持有。

扩展边界：

- **新 harness 产品族**：实现并导出完整产品族。`getRequiredPaths(env_vals, home_cache)` 只服务 sandbox，以 RequiredPath 区分已有授权与 owned cache 资源，并复用基类 POSIX 依赖发现；Harness 通过 Execution 的公开取消信号协作结束自身阻塞；其他 Factory、Harness、Serializer 合同保持不变。
- **Native 工具**：在 native 工具定义与校验中加入已知名称，并由 `allowedTools` 显式授权；工具调用与模型响应的 JSON 由具体实现内部处理。
- **Native 传输**：HTTP worker 通过 Execution 子进程运行，requestTimeout 只约束单次 HTTP；更换传输遵守 ExecutionResult 与共享 AgentResult 的映射边界。
- **Agent 配置与上下文持久化**：Builder 通过无参数 `default()`／`getProviderList()` 读取 HOME/config.json，通过 save/load 管理不含 HOME 系列的实例蓝图。AgentContext 缺省使用 HOME_CONTEXTS，也接受显式目录。

待定事项包括上下文仓库跨 Agent 保存互斥、媒体回退的正文交付、基于本地 server SSE 的 token 级流式扩展和更多产品对标准 TurnContext 的无损映射。固定执行配置与运行态通过 EnvConfig 提供，字段与执行接口见 5.3。
