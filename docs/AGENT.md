# Agent 执行包：Agent、Harness 与 Execution

本文讨论通用 Agent 执行包的参与者、用例、功能边界与结构模型。它协调调用方任务、上下文、模型执行和系统工具，业务流程由调用方管理。`agentrig` 下的 agent、harness、exec 集中在同一 Python 包，执行依赖方向为 **agent → harness → exec**；具体 Harness 实现继承公共基类。

**范围与状态：本文是独立 Python 包 `agentrig` 的设计基线。** Agent 是工作对象，持有配置、所选 Harness 和常驻 Execution（`agent.exe`），支持上下文管理器协议（`with Agent(builder) as agent:`）与同步／流式／异步调用（`run`／`stream`／`arun`／`astream`）；调用方直接通过 `AgentContext()` 创建并持有上下文实例。包入口为 `agentrig`。独立 Builder 在未配置全局默认时默认 harness name 为 `native`，另一产品为 `opencode`；Builder build 时从 `agentrig.harness.__all__` 解析同名具体 HarnessFactory，不保存 Factory 类型或产品注册表。默认 `~/.agents/agentrig/config.json`（由 `scripts/config.py` 维护）保存 `provider_config` 与可选全局默认项（`default_harness`、`default_model`、`default_options`，均可为 `null`），供 `AgentConfigBuilder.default()` 与 `getProviderList(home=None)` 读取；Builder 自身的全量静态配置快照可通过 `save(path)` / `load(path)` 序列化到任意独立文件，与全局默认文件完全解耦。下游应用通过公开 Builder 接口注入自身的产品选择、模型和资源声明。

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
| 对话式工作与任务交付 | Agent、AgentContext、AgentResult、AgentResultStatus、Harness 内部运行入口 | 调用方显式提供 `AgentContext()` 与 Prompt（支持简易构造），可选 `run`／`stream`／`arun`／`astream`；Agent 支持 `with` 语句，构造时创建常驻 `exe`，close 时释放 |
| 常驻内容与完整上下文 | PersistContext、TurnContext 子类、产品 HarnessSerializer／HarnessContext | persist 保存 system／project，Prompt 保存本轮正文、文件与技能名列表 `skills`，turns 是调用方可直接增删改排的异构有序列表；运行与 token 统计复用同一产品投影规则 |
| 适配不同 harness | HarnessFactory 抽象工厂、产品 Harness／Serializer／Context、单 harness 配置 | 公共生命周期统一，产品配置和所需白名单路径由具体 Factory 声明和校验 |
| 执行系统工具 | Execution、ExecutionResult、原生工具事件 | Native 只提供显式授权的 `run_command`；工具执行进入 exec 约束范围，OpenCode 使用其原生工具；标准 ToolCall 覆盖 8 类高频工具 |
| 沙箱及资源回收 | EnvConfig、Execution | `EnvConfig` 区分冻结的用户配置字段与 `runtime_*` 生效状态；build 自动合并调用方 `paths` 与 `Factory.getRequiredPaths` 进 `runtime_paths`；`Execution` 随 Agent 存续且不持有配置状态，仅按 `cfg.env.runtime_*` 落实原路径白名单不做虚拟映射 |
| 会话恢复 | AgentContext、上下文目录、产品 Context | 托管历史由调用方持有或经 `AgentContext.load(id, directory)` 显式加载；产品原生会话只用于一次 Harness 运行内的投影，不成为 AgentContext 字段 |
| 判断任务成果 | AgentResult 与调用方持有的 AgentContext | AgentResult 描述执行终态；调用方按自己的目标判断成果是否可用 |

### 1.2 设计约束

- 执行职责分为 Agent 编排、HarnessFactory 产品构造、Harness 产品运行与 exec 系统操作；运行配置值与上下文定义在 utils，静态配置目录读写和构造由 `agentrig/utils/configbuilder.py` 的 AgentConfigBuilder 负责。ProviderConfigBuilder 提供静态方法取得并验证 provider 的 ModelSpec；具体 HarnessFactory 通过类方法提供产品或安装配置声明的 ModelSpec。不存在独立 ModelConfig 或参与构建校验的 `models.json` 缓存（任何可选磁盘 `cache/` 仅作可丢弃加速提示）。
- Agent 通过 Harness 协调执行，双方通过通用 AgentContext 交换上下文；Prompt、Reasoning、Answer 和 ToolCall 都是 TurnContext，ToolCall 再分为 8 个标准工具子类和 CustomToolCall。
- Builder 保存 HarnessConfig(name, options)，build 时导入 `agentrig.harness`，只检查 `__all__` 明确导出的 HarnessFactory 具体子类，并按 Factory.name 精确匹配。选中的 Factory 以 `validate(builder)` 完整核实安装、可执行性、provider、模型与 options（含 `model.effect` 诚实校验与非交互拒绝 `"ask"`），并由 `getRequiredPaths(env_vals)` 声明产品所需原路径白名单由 build 自动并入 `EnvConfig.runtime_paths`；再由 `createHarness(config)` 原子创建同产品的 Harness 与无状态 Serializer。Factory 不进入 Config，也不由 Agent 长期持有。
- Agent 构造时创建常驻的 Execution（`agent.exe`，与 Agent、Harness 生命周期同构），运行期动态环境变量统一归口 `agent.cfg.env`（`runtime_env_vals()`／`setEnv`／`updateEnv`／`unsetEnv`）维护，`Execution` 不持有配置状态。`Agent.run`／`stream`／`arun`／`astream` 开始时创建唯一 AgentResult（`status` 为闭合枚举 `AgentResultStatus`，不含 `error_kind`）、复位 `exe` 取消状态，并把常驻 `exe`、AgentContext、该结果与可选 `on_turn` 交给 Harness.run。Harness 统一生命周期、公开只读 state，经模板方法 `run` 委托受保护钩子 `_run`；同产品无状态 HarnessSerializer 以 `cfg.env.runtime_workspace` 为路径基点把 AgentContext 序列化为 HarnessContext，具体 Harness 消费 ExecutionResult（可经 `on_stdout`／`on_stderr` 实时消费子进程输出），并在执行中与结束时调用增量 `deserialize(source) -> list[TurnContext]` 按游标译出新增 turn。OpenCode 产品族为 OpenCodeHarness／OpenCodeSerializer／OpenCodeContext，Native 产品族为 NativeHarness／NativeSerializer／NativeContext；不存在跨产品 Serialized 中间值，也不单设平行事件类。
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
| 指导与材料的装配 | AgentContext 的 system／project／Prompt 路径与 `skills` 字段、具体产品 Serializer；正文由调用方组合 | Serializer 以 `cfg.env.runtime_workspace` 解析相对 Path 并投影 `Prompt.skills`，双向转换 AgentContext 与产品 Context；技能发现、记忆与产品内部历史由具体产品管理 |
| 模型与工具的接入 | 具体 Factory 的构造和原生扩展机制；Native 产品族内部提供最小模型循环与工具执行 | 模型服务客户端、工具接口与回调支持范围由具体产品决定 |
| 执行资源与隔离 | EnvConfig 提供配置与 `runtime_*` 状态，Execution 落实命令执行 | 可见范围只由 `EnvConfig.runtime_workspace`／`runtime_paths` 决定；sandbox 校验原路径白名单且不建立虚拟映射，host 不校验并由 harness 负责；非交互包拒绝 `"ask"`，不得静默继承宿主 `"ask"` |
| 运行期间协作 | 同一个 AgentResult 逐步记录本次输出与终态；`stream`／`astream` 直接产出新增 `TurnContext` | 产品私有事件由具体实现经 `HarnessContext` 吸收并由增量 `Serializer.deserialize` 译出 |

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

HarnessFactory 是无运行状态的抽象工厂，公开 `name`、`validate(builder)`、`default(builder)`、`getProvidedModelList()`、`getHarnessOptions()`、`getRequiredPaths(env_vals)` 与 `createHarness(config)`。Builder 只从 harness 包 `__all__` 解析具体 Factory；Factory.validate 的 docstring 说明配置要求，校验错误列出已提供和缺失字段名但不泄露值；Factory.default(builder) 读取该产品本机安装的真实默认配置并同步写入自身 `name`，`HarnessConfigBuilder.default` 先在候选 Builder 上完成读取，遵循 ACB 统一的覆盖语义，允许 Factory 覆盖 `harness.name`、`harness.options`、`model` 与 `provider`（禁止改写 `env`），并仅在成功后一次性注入原 Builder，失败或越权修改不改变原 Builder；build 时自动把 `Factory.getRequiredPaths(env_vals)` 合并进冻结后的 `EnvConfig.runtime_paths`（`EnvConfig.paths` 原样保留调用方声明供派生）。Factory.createHarness 原子创建同产品 Harness 与无状态 Serializer，调用方不能单独取得 Serializer。Harness 组合持有 Serializer 和公开只读 state；`run` 通过 Serializer 把 AgentContext 转为同产品 HarnessContext，在 `_run` 执行中及收尾时通过增量 `deserialize(source) -> list[TurnContext]` 按游标译出新增 turn。Factory 不写入 Config，也不由 Agent 长期持有。

执行职责集中在 `agentrig` 包内，Agent 编排代码位于包根模块。通用配置与上下文契约归 utils，Builder 也归 utils 的构造层，布局如下：

```text
agentrig/
  __init__.py         # Agent 与明确的公共出口
  agent.py            # Agent 工作对象
  utils/config.py     # AgentConfig、HarnessConfig、ProviderConfig 与 ModelSpec 等值
  utils/configbuilder.py  # AgentConfigBuilder、ProviderConfigBuilder、持久化及嵌套 Builder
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

AgentConfig 持有 HarnessConfig(name, options)、ProviderConfig、构造期选定的 ModelSpec 与 EnvConfig（含 `home`）；它是运行时配置和配置资源的唯一管理者，不持有 Factory 或文件持久化接口。除 Builder 构建链外，Agent、Harness 和 exec 只与 AgentConfig 对接，不另行持有其子配置。默认 `~/.agents/agentrig/config.json`（由 `scripts/config.py` 维护）保存 `provider_config` 与可选全局默认项（`default_harness`、`default_model`、`default_options`，均可为 `null`），运行环境（`home`、`workspace`、`paths`、`env_vals`、`mode`）绝不进入该全局默认文件；调用方经 `AgentConfigBuilder.default()` 读取后仍可显式覆盖任意字段。另方面，`builder.save(path)` / `AgentConfigBuilder.load(path)` 面向调用方指定的独立配置文件路径，完整序列化并恢复 Builder 的全部静态字段（`env`、`harness`、`provider_config`、`model`），与 `~/.agents/agentrig/config.json` 无关。options 是自由 JSON，公共层校验形状、冻结并深拷贝，具体键由解析出的 Factory.validate 校验。ProviderConfig 是按 provider 名索引的冻结映射，ProviderSpec 包含必填 `name`、API 格式、gateway、api_key 与以 ModelSpec 表达的自述模型。Builder 管理全局默认读取、独立配置文件序列化／反序列化、静态 provider 资源查询、Factory 解析与构建；不存在独立 ModelConfig。

调用方注入提示词组合回调时，上游不导入下游调用方；接口只约束通用参数与返回值，业务含义由回调闭包及其拥有者解释。

### 2.3 协调责任

**Agent 负责协调任务与执行契约，HarnessFactory 负责产品族构造，Serializer 负责双向上下文投影与增量译出，具体 Harness 负责模型响应和工具迭代，exec 负责系统操作与隔离。**

| 对象 | 职责 |
| --- | --- |
| 调用方 | 提供目标、指导、材料和显式外部能力，判断执行结果是否满足自身目标 |
| Agent | 持有 `cfg`、所选 `Harness` 与常驻 `Execution`（`exe`），支持 `with` 上下文管理，提供 `run`／`stream`／`arun`／`astream`，在调用方线程安全追加 `context.turns`，返回或末尾产出权威 `AgentResult` |
| AgentContext | 由调用方通过 `AgentContext()` 直接创建并持有，保存 `persist` 与可编辑 `turns`；不保存运行环境、取消、能力或产品会话字段 |
| HarnessFactory | 按 name 被 Builder 解析；验证 Builder，提供产品模型／options／所需原路径，原子创建匹配 Harness 与无状态 Serializer |
| HarnessSerializer／HarnessContext | 无状态双向转换 AgentContext 与具体产品上下文；`deserialize(source)` 按游标增量译出新增 `list[TurnContext]`；运行和 `tokenUsage` 复用同一投影规则 |
| Harness | 持有 cfg，管理公开 state 和单次运行模板流程（`run` → `_run`），组合拥有无状态 Serializer；消费 Agent 传入的 Execution 与 AgentResult，经可选 `on_turn` 推出增量 turn |
| 具体 Harness | 实现 `_run`，消费同产品 Context，调用原生产品，解析模型响应，处理工具反馈与原生会话，按会话真实完成态裁定 `AgentResultStatus` |
| exec | `Execution` 随 Agent 常驻（`agent.exe`），不持有配置状态；每次 `execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 从 `cfg.env.runtime_*` 读取工作区、白名单与常驻环境变量（叠加单条命令 `env` 覆盖），支持流式管道回调、取消与进程回收并返回 `ExecutionResult` |

调用方可以显式授权模型访问命令或服务。NativeHarness 的 `run_command` 只执行经过产品配置允许的命令。

### 2.4 外部视角与单一包入口

**外部看到的是一个可配置、可复用的 Agent 执行器。** 调用方为它选择执行实现、提供指导与执行条件，再提交任务，取得结果或继续已有会话。agent／harness／exec 是内部责任划分，调用方通过单一入口使用。

包名为 **`agentrig`**，根入口导出 `Agent`、`AgentConfig`、`AgentConfigBuilder`、`ProviderConfigBuilder`、`ApiFormat`、`ModelSpec`、`ProviderSpec`、`AgentContext`、`AgentResult`、`AgentResultStatus`，以及调用方编辑上下文所需的 `PersistContext`、`SystemContext`、`ProjectContext`、`TurnContext`、`Prompt`、`Reasoning`、`ReasoningState`、`Answer`、`ToolCall`、`ToolStatus` 和全部 8 个标准 ToolCall 子类（`ReadToolCall`、`WriteToolCall`、`EditToolCall`、`GrepToolCall`、`GlobToolCall`、`BashToolCall`、`WebFetchToolCall`、`SubagentToolCall`）与 `CustomToolCall`。配置值与上下文定义在 utils，Builder 定义在 `utils/configbuilder.py`。`HarnessFactory`、`Harness`、`HarnessSerializer` 与 `HarnessContext` 是 `agentrig.harness` 的扩展合同；该包 `__all__` 还明确导出具体 Factory，Builder 只经这些公开出口解析产品。`EnvConfig` 区分用户配置（`home`、`workspace`、`paths`、`env_vals`、`mode`）与运行态（`runtime_workspace`、`owns_workspace`、`runtime_paths`、`runtime_env_vals()`／`setEnv`／`updateEnv`／`unsetEnv`）；具体产品 Context 和原生事件留在产品边界。

普通调用使用 `Agent`、`AgentConfigBuilder`、`AgentContext` 与 `AgentResult`；`Agent` 直接承担任务，支持 `with Agent(builder) as agent:`，提供 `run`／`stream`／`arun`／`astream`。高级接入与具体实现扩展复用已有设施：

| 使用场景 | 使用入口与公共名称 | 对外含义 |
| --- | --- | --- |
| 普通／流式／异步任务调用 | `Agent`、`AgentConfigBuilder`、`Prompt`、`AgentResult`、`AgentResultStatus` | 组合 Builder 后构造 `with Agent(builder) as agent:`，调用 `run`/`stream`/`arun`/`astream(context, prompt)`（接受 `Prompt`、`str`、`(str, files)` 或 `(str, files, skills)`），读取结果或实时接收 `TurnContext` |
| 声明指导与材料 | `AgentContext` | 直接 `AgentContext()` 创建并编辑 `persist.system`／`project` 和 `turns` 有序列表；产品 Serializer 负责投影 |
| 保存或延续对话 | `AgentContext.save`／`load`／`listContexts` | `AgentContext()` 新建调用方持有的实例；`save(directory)`、`load(id, directory)` 与 `listContexts(directory)` 直接按显式目录路径持久化，无需先构造 `Agent` |
| 设置执行约束与常驻环境 | `EnvConfig`、`Agent.cfg.env`、`Agent.exe` | 调用方在 Builder 设置工作区、额外可见路径、初始环境变量与模式；运行期动态环境变量通过 `agent.cfg.env.setEnv/updateEnv/unsetEnv` 维护；Agent 构造时创建常驻 `agent.exe`，`close()` 时关闭 |
| 接入新 harness（扩展点） | `HarnessFactory` 产品族 | 导出具体 Factory，并提供匹配的 `Harness`（实现 `_run`）、无状态 `Serializer`（实现 `serialize`、增量 `deserialize` 与 `tokenUsage`）与 `Context`；无需修改名称映射表 |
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

Builder build 时解析唯一 Factory 并调用 `validate(builder)`；不存在与 `default` 重合的 `prepare` 旁路。需要显式加载某个产品本机真实默认配置时，调用 `builder.harness.default(target)`（`target` 可为产品名或导出 Factory 类）；未配置全局默认时独立 Builder 默认 `host` 和 `native`，选择 OpenCode 使用 `builder.harness.name("opencode")` 或 `builder.harness.name(OpenCodeHarnessFactory)`。宿主原生 auth/session 由 OpenCode 产品族处理；sandbox 下所需配置、数据库和资源仍须由 Builder 显式提供并授权，且非交互模式下禁止 `"ask"` 权限。应用侧 Config 到 name、options 和资源声明的转换由下游完成。

### 2.5 Agent 对象与输入契约

#### 2.5.0 API 设计哲学

使用者通过 `agent.run(context, prompt)`（或 `stream`／`arun`／`astream`）委托工作：`prompt`（`Prompt` 实例、字符串、`(content, files)` 二元组或 `(content, files, skills)` 三元组）说明本次要求、文件与引用技能，上下文提供材料、规则和已有对话。Agent 返回本次执行记录，调用方按自己的任务目标判断成果是否可用。

##### 连续工作时，哪些状态应当保留？

同一个 Agent 连续运行时可以读取上次写入工作区（`cfg.env.runtime_workspace`）的文件，并通过 `agent.cfg.env`（`runtime_env_vals()`／`setEnv`／`updateEnv`／`unsetEnv`）维持跨 run 的常驻环境变量与执行边界（即使底层 `bwrap` 按单次子进程实现，常驻环境状态也是面向使用者的产品语义）。对话保存在调用方持有的 `AgentContext` 中：传入新 `AgentContext()` 可以在同一工作区开始新对话，沿用原上下文则保留已有交互，包括取消前已追加的轮次。

Builder 保存构建意图，每个 Agent 的 `AgentConfig` 统一管理其运行时配置和资源。`EnvConfig` 上无前缀字段（`home`、`workspace`、`paths`、`env_vals`、`mode`）严格保存冻结后的用户配置，与 `EnvConfigBuilder` 1:1 同名同义；运行期物化、合并与可变状态统一归 `runtime_workspace`、`owns_workspace`、`runtime_paths` 与 `runtime_env_vals()`。`AgentConfig.toBuilder()` 直接 1:1 还原这五个干净配置字段：`home` 原样沿用，显式指定的工作目录沿用原路径，自动分配的工作区仍为 `None`；`paths` 只还原调用方原始声明，不把上一个产品的自动附加路径或运行期注入环境变量带入新 Builder。`env.home` 仅供 AgentRig 宿主机数据目录使用，绝不自动并入 `runtime_paths` 沙箱白名单。Agent 不提供同名捷径。

##### 更换执行产品时，哪些约定应当保持一致？

更换执行产品时，调用方仍用 Prompt 和上下文表达任务。具体 Harness 负责转换输入并判断当前 turns 是否可无损表达；不支持的产品结构返回 `AgentResultStatus.UNSUPPORTED`。

调用方通过 `builder.env.paths(...)` 授权任务材料和客户端等额外路径；`build()` 解析出对应 `HarnessFactory` 后自动调用 `Factory.getRequiredPaths(env_vals)` 将产品自身所需的解释器、二进制和包资源原路径合并进最终冻结的 `cfg.env.runtime_paths`（`cfg.env.paths` 原样保留调用方声明）。`Execution` 只按冻结 `cfg.env.runtime_paths` 落实原路径白名单隔离，不做虚拟映射，也不在运行期扩大白名单。

#### 配置接口与使用示例

`Agent(builder)` 让 Builder 按 `builder.harness.name()` 从 `agentrig.harness.__all__` 解析唯一 HarnessFactory。Builder 先调用 `Factory.validate(builder)`，再自动合并 `Factory.getRequiredPaths(env_vals)` 进 `runtime_paths` 并冻结 AgentConfig；Agent 随后使用同一 `Factory.createHarness(config)` 原子创建匹配的 Harness 与无状态 Serializer，并同时构造常驻 `Execution(config)`（`agent.exe`）。Factory 不写入 Config，也不由 Agent 长期持有。模型候选在构建前取得：`ProviderConfigBuilder.getProvidedModelList(spec)`（静态方法，直接接收 `ProviderSpec`）从 provider 网关发现候选，`HarnessFactory.getProvidedModelList()` 提供产品或安装配置声明的候选。调用方从这些 ModelSpec 中选择并写入 Builder；Agent 构造不再打开第二条模型发现链。留空时是否允许由具体 Factory.validate 的合同决定。

根 Builder 提供 `env`、`harness`、`provider`、`model()`、`validate()`、`build()`、全局默认读取（`default()`、`getProviderList(home=None)`）以及 Builder 完整快照序列化入口（`load(path)`、`save(path)`）。**ConfigBuilder 族遵循统一设计规范：对于目标 Config 所需的每个静态字段，对应 Builder 都提供同名 callable 配置方法（无参读取、传参写入并返回根 Builder）以及对应的私有存储成员**（例如 `env.home(value)` 对应 `-_home`，`env.env_vals(value)` 对应 `-_env_vals`，`provider.providers(value)` 对应 `-_providers`，`harness.name(value)` 对应 `-_name`，根 `model(value)` 对应 `-_model`）。`build()` 先执行纯值校验、Factory.validate(builder) 与 `Factory.getRequiredPaths` 合并，再冻结配置。`AgentConfigBuilder(source)` 接受 Builder 或 AgentConfig，直接 1:1 复制静态构建输入（`home`、`workspace`、`paths`、`env_vals`、`mode`、name、options、model、providers）。`cfg.toBuilder()` 不读取磁盘、不复制自动合并的产品路径、运行期动态环境变量、已解析 Factory 或产品实例。

字段沿所属对象访问，多词字段用 `snake_case`（如 `env_vals`），动作用小驼峰（如 `getProvidedModelList`）。链式设置返回根 Builder，读取操作返回对应值。`harness.name(value)` 接受产品名字符串或 `agentrig.harness.__all__` 中导出的具体 `HarnessFactory` 子类并保存其名称纯值，`harness.name()` 读取名称；`harness.default(target=None)` 查验唯一导出 Factory，在候选 Builder 上委托 `Factory.default(builder)` 显式读取本机产品真实默认配置，核实候选未改写 `env` 且 name 等于 Factory.name 后，按覆盖语义一次性提交 `harness.name`、`harness.options`、`model` 与 `provider`，任何失败或越权修改均保持原 Builder 不变；独立 Builder 在未配置全局默认时默认名称为 `native`。`ProviderConfigBuilder` 通过 `providers(value)`（支持 `Mapping[str, ProviderSpec]` 或 `Sequence[ProviderSpec]`）管理 provider 草稿，并通过静态方法 `getProvidedModelList`／`verified` 提供构建期网关探测与验证；`ProviderConfig` 只作为构建完成后的冻结值进入 `AgentConfig`。

`EnvConfigBuilder` 暴露 `home(value)`、`workspace(value)`、`paths(value)`、`env_vals(value)` 与 `mode(value)` 五个同名 callable 方法（对应私有 `-_home`、`-_workspace`、`-_paths`、`-_env_vals`、`-_mode`）。`home` 默认动态解析为 `Path.home() / ".agents" / "agentrig"`（由 `EnvConfig.defaultHome()` 提供，不随模块导入固化），且绝不并入沙箱白名单 `runtime_paths`；`workspace` 可以留空，表示为该 Agent 自动分配临时工作区（物化为 `cfg.env.runtime_workspace`，`owns_workspace=True`）。

`paths` 是调用方为 sandbox 声明的额外授权，每项在内存中为 `(Path, bool)`，可指向普通文件或目录；`build()` 时会自动将所选 Factory 的 `getRequiredPaths` 合并到 `EnvConfig.runtime_paths`，同时 `EnvConfig.paths` 原样保持调用方声明。`runtime_workspace` 天然可读写，不必再加入 `paths`。`mode` 是 `host` 或 `sandbox`。`env_vals(value)` 设置或读取初始环境变量映射；名称和值的完整校验及冻结由 `AgentConfigBuilder.validate()`／`build()` 统一完成。运行期间需要动态注入或更新环境变量时，统一通过 `agent.cfg.env`（`setEnv`／`updateEnv`／`unsetEnv`）维护，`runtime_env_vals()` 返回线程安全的只读快照；单条子进程命令还可通过 `exe.execute(..., env=...)` 做局部覆盖。

`harness.options(value)` 设置产品选项，`harness.options()` 读取当前值。name 与 options 是 HarnessConfig 的全部字段；配置值不引用 Factory。`build()` 调用匹配 Factory.validate(builder) 解释选项，遇到缺项、未知项、非交互禁止项（如 `"ask"`）、安装或可执行性问题时报告已提供和缺失字段名。冻结后的纯值通过 `cfg.harness` 读取。

调用方用 Builder 选择实现、设置工作区，再将 Builder 交给 `Agent`。provider 来自已保存的 Agent 设置。以下两个 Builder 分别选择 OpenCode 和 Native：

```python
base = AgentConfigBuilder.default().harness.name("opencode").env.workspace(repo)
native = AgentConfigBuilder(base).harness.name("native")
```

既有 Agent 需要派生配置时，通过其 `cfg` 调用 `AgentConfig.toBuilder()`。派生后重新 `build()`，原 `AgentConfig` 和 Agent 保持不变：

```python
next_agent = Agent(agent.cfg.toBuilder().env.workspace(other_repo))
```

模型是构造期固定值。构建前，配置维护者可直接调用静态方法 `ProviderConfigBuilder.getProvidedModelList(spec)`（接收 `ProviderSpec`），或直接调用具体 Factory 类方法（如 `OpenCodeHarnessFactory.getProvidedModelList()`）取得 ModelSpec；前者无须已保存或已绑定的 Builder 实例即可查询网关，后者只读取产品或安装配置提供的模型，不构造运行实例。选择通过 `builder.model(spec)` 写入；`AgentConfig.model()` 只读返回最终固定值。需要不同模型时，用另一个 Builder 选择另一个 ModelSpec 并构造新的 Agent。

```python
spec = base.provider.providers()["my-provider"]
models = ProviderConfigBuilder.getProvidedModelList(spec)
selected = models[0]  # 标准 /models 仅提供身份
agent = Agent(base.model(selected))
agent.cfg.model()  # 构造期固定值
```

`AgentConfigBuilder.default()` 从全局默认目录 `~/.agents/agentrig` 读取并严格解析 `config.json`，返回含默认 `env.home`、`provider` 与可选全局默认项（`default_harness`、`default_model`、`default_options`）的 Builder。若只需要静态读取已保存的 provider 资源而不构造完整 Builder、不注入 `default_*`，调用静态方法 `AgentConfigBuilder.getProviderList(home=None) -> list[ProviderSpec]`（`home=None` 时使用 `EnvConfig.defaultHome()`）。若全局默认文件中配置了 `default_harness`、`default_model` 或 `default_options`，`default()` 将其原样写入返回的 Builder 对应字段（`default_harness` 为 `null` 时使用默认 `native`；Builder 从不自行猜测模型），调用方随后可显式覆盖。读取失败不创建文件。另方面，`builder.save(path)` 与 `AgentConfigBuilder.load(path)` 面向调用方显式指定的独立 JSON 文件路径，用于将 Builder 的**全部**静态字段（`env`、`harness`、`provider_config`、`model`）序列化到该文件或从中完整恢复，与 `~/.agents/agentrig/config.json` 完全解耦。Builder 的 `build()` 不隐式读文件；未加载 provider 时使用 Builder 当前值，产品要求 provider 时由 Factory.validate 明确失败。

`default_options` 属于该全局默认文件有效的 `default_harness`；harness 省略或为 null 时有效产品为 native。`harness.name(value)` 先校验名称或导出 Factory 类，有效产品变化时原子清空当前 options，同一有效产品保留，非法输入不改变状态。调用方显式设置 harness 后再设置该产品的 options，也可用显式 model（包括 null）覆盖静态 `default_model`。

全局默认文件 `~/.agents/agentrig/config.json`（由 `scripts/config.py` 维护）顶层允许 `provider_config` 与可选全局默认项（`default_harness`、`default_model`、`default_options`，均可为 `null`）；运行环境（`home`、`workspace`、`paths`、`env_vals`、`mode`）绝不进入该全局默认文件。独立 Builder 快照文件（由 `builder.save(path)` 写出、`AgentConfigBuilder.load(path)` 读回）顶层固定包含 `env`（`home`、`workspace`、`paths`、`env_vals`、`mode`）、`harness`（`name`、`options`）、`provider_config` 与 `model` 四个字段，实现 Builder 全部静态状态的无损往返。两种文件中的 `provider_config` 条目均包含 `api_format`、`gateway`、`api_key` 与 `models`；`models` 是完整的自述 ModelSpec 列表。`ApiFormat` 是闭合字符串枚举，初始成员为 `OPENAI = "openai"` 与 `OPENAI_COMPATIBLE = "openai-compatible"`；前者表示 OpenAI 原生 API 语义，后者表示通用 `GET /models` 与非流式 `POST /chat/completions` 契约。未知格式、未知键、缺字段 ModelSpec、重复名称、provider／API 格式不一致或非法值拒绝。`ProviderConfigBuilder.getProvidedModelList(spec)` 是显式静态网络发现入口；`ProviderConfigBuilder.verified(spec, model=None)` 检查 provider 可用性，并可核实给定 ModelSpec 是否由该 provider 实际提供。`builder.validate()` 与 `build()` 校验冻结值及其关系，不把一次网络验证伪装成永久可用性。

配置读取与序列化的明确签名与语义见 3.2.1。`AgentConfig.toBuilder()` 是运行配置的派生入口，不读取磁盘；读取全局默认配置调用 `default()` / `getProviderList(home=None)`，序列化或恢复单个 Builder 完整静态蓝图调用 `save(path)` / `load(path)`。

`ProviderSpec` 自包含必填 `name: str`、`api_format: ApiFormat`、gateway、api_key 与自述 `models`；持久化 `config.json` 中 `provider_config` 仍以 provider 名为外层键，加载时由键填充 `ProviderSpec.name`，`ProviderConfig` 要求映射键与 `spec.name` 一致（也支持直接传入 `Sequence[ProviderSpec]` 按 `spec.name` 建索引）。gateway 必须是绝对 HTTP／HTTPS URL 且不含 userinfo、query、fragment、空白或控制字符。ProviderSpec 的 `models` 直接持有 ModelSpec，不再存在 ModelEntry。每个持久化 ModelSpec 都显式包含 provider、api_format、name、effects、effect、context_window 与 max_tokens 七个字段；provider 与 api_format 必须与父 ProviderSpec 相同，effects 是字符串数组，effect／context_window／max_tokens 可为 null 但不能省略。`effect=None` 表示能力描述或使用默认推理强度，非空 effect 必须属于 effects。ProviderConfigBuilder 负责维护 provider 构建输入并从网关取得、验证 ModelSpec；最终的 ProviderConfig、ProviderSpec、HarnessConfig、EnvConfig 与选中 ModelSpec 都由 AgentConfigBuilder 在同一次 `build()` 中统一形成并装入 AgentConfig。运行时各 Harness 只通过 AgentConfig 取得配置并组织请求。

OpenCode 可在未提供 provider 文档时使用其本机配置运行；需要显式读取本机默认配置或模型候选时，调用方通过 `harness.default(...)` 或直接调用 `OpenCodeHarnessFactory.getProvidedModelList()`：

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext
from agentrig.harness import OpenCodeHarnessFactory

builder = AgentConfigBuilder().env.workspace(repo).harness.default(OpenCodeHarnessFactory)
models = OpenCodeHarnessFactory.getProvidedModelList()
builder.model(models[0])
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
| AgentConfig | 每个 Agent 唯一的运行时配置资源管理者；Config 值不依赖 Factory | 冻结并持有 HarnessConfig(name, options)、ProviderConfig、EnvConfig（含 `home` 等用户配置与 `runtime_*` 生效状态）、选定 ModelSpec 与实际运行资源；统一释放其拥有的资源，不管理 Factory 或配置文件持久化。 |
| AgentConfigBuilder | 根构建器，负责全局默认读取（`default`/`getProviderList`）、完整静态配置序列化（`save`/`load`）、Factory 解析与候选校验 | 组合 ProviderConfigBuilder、EnvConfigBuilder 与 HarnessConfigBuilder；各子 Builder 均以同名 callable 与私有存储管理字段；build 时自动合并 `Factory.getRequiredPaths` 进 `runtime_paths`；不把 Factory 写入 Config。 |
| HarnessFactory | 无运行状态的抽象工厂 | 具体 Factory 由包 `__all__` 导出；validate(builder) 完整核实产品配置，default(builder) 显式读取本机产品真实默认配置并注入 Builder，getRequiredPaths(env_vals) 声明产品所需原路径白名单，createHarness(config) 原子创建同产品 Harness 与无状态 Serializer。 |
| HarnessSerializer／HarnessContext | 无状态的产品上下文双向投影合同与具体产物 | Serializer 无运行状态、无需关闭；`serialize` 生成同产品 Context，增量 `deserialize(source) -> list[TurnContext]` 按游标译出新增 turn，幂等可多次调用；`tokenUsage` 复用同一投影。 |
| ProviderConfigBuilder | provider 静态草稿及静态网关发现／验证入口 | 通过 `providers(value)` 维护草稿（支持映射或 `ProviderSpec` 序列），通过静态方法 `getProvidedModelList(spec)` 与 `verified(spec, model=None)` 直接基于 `ProviderSpec` 探测／验证；不单独构建或发布 ProviderConfig。 |
| ProviderSpec | name、api_format、gateway、api_key 与自述 models 的不可变 provider 规格 | 自包含 `name`；由 ProviderConfig 按 `spec.name` 索引，ModelSpec 的 provider 与 api_format 必须与所属 ProviderSpec 一致。 |
| ApiFormat | provider 与模型使用的闭合 API 格式枚举 | 初始仅 `openai` 与 `openai-compatible`；新增格式须随实现版本显式增加，配置不得携带任意字符串。 |
| ModelSpec | provider、api_format、name、effects、effect、context_window、max_tokens 的不可变模型规格 | `effect=None` 表示能力描述或默认选择；设置 effect 后表示选中的推理强度。可来自 provider 或 HarnessFactory 类方法，最终选中值由 AgentConfig 持有。 |
| AgentContext | 调用方通过 `AgentContext()` 创建并持有的 `PersistContext` 与可编辑 `list[TurnContext]` | persist 必需组合 system 与 project；turns 可由调用方任意追加、删除、替换和重排。每次 run 传入并由 Harness 临时借用；`Agent` 在调用方线程安全追加新增 turn；`Agent.close` 不删除、不失效实例或 contexts 文件。 |
| AgentResult / AgentResultStatus | 单次调用的可变运行记录与闭合状态枚举（`PENDING`/`RUNNING`/`SUCCEEDED`/`FAILED`/`CANCELLED`/`UNSUPPORTED`），无 `error_kind` | Agent 在 `run`/`stream`/`arun`/`astream` 开始时创建并最终返回／末尾产出；控制流看 `status`，失败说明看 `error`，工具级明细在 `context.turns` 中由 `added_turn_ids` 索引。 |
| Execution | 随 Agent 常驻（`agent.exe`）的无配置进程执行、流式管道、取消和原路径白名单执行边界 | 与 Agent 生命周期同构：构造接收同一 AgentConfig，不持有环境变量等配置状态；每次 `execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 读取 `cfg.env.runtime_*` 并支持单条命令 env 覆盖与流式输出回调；`Agent.close` 时关闭。 |
| Harness | 随 Agent 存续，持有同一 cfg，组合拥有无状态同产品 Serializer，公开只读 state，可承担多次运行 | 模板方法 `run` 管理生命周期、序列化与兜底反序列化，受保护钩子 `_run` 执行产品协议并经 `on_turn` 增量推出 `TurnContext`；具体 Harness 消费 ExecutionResult 并更新 AgentResult。 |

独立工作直接通过 `AgentContext()` 创建实例（一次性无状态调用可简写为 `agent.run(AgentContext(), "...")`）；延续同一实例直接再次 run，跨调用恢复通过 `AgentContext.load(id, directory)` 读取（`directory` 可指向 `agent.cfg.env.home / "contexts"` 或任意调用方目录，无需先构造 `Agent`）。同一 Agent 或同一 context 的重叠运行在请求前拒绝。

```python
context = AgentContext()
first = coder.run(context, "检查登录流程")
second = coder.run(context, ("按刚才的结论继续修改", ["./src/auth.py"]))
context.save(coder.cfg.env.home / "contexts")
```

#### 2.5.2 构造与输入默认值

- `Agent.run`/`stream`/`arun`/`astream(context, prompt)` 接受 `Prompt` 实例或简易输入（`str`、`(content, files)` 二元组或 `(content, files, skills)` 三元组），经 `Prompt.fromInput(prompt)` 规范化为 `Prompt`，先完成 `context.validate()`、重复 id 检查与 `Serializer.serialize(...)` 前置校验／投影后再追加到 `context.turns`。稳定 system／project 来源由调用方写入 `context.persist`。
- 调用方把本轮指令组合为 Prompt；上游使用正文、技能名和 SystemContext／ProjectContext／Prompt 直接保存的 Path。
- `AgentContext` 是调用方持有的独立内存对象，不设 base；SystemContext.skills、ProjectContext.files 和 Prompt.files 直接保存 Path，不做相对路径拼接。Serializer 投影时才以 `cfg.env.runtime_workspace` 解释相对路径。只有显式调用 `context.save(directory)` 才写入指定目录的 `{id}.json`。
- 公共路径入口接受 `str | Path`，用 `isinstance(value, (str, Path))` 校验并转为 Path 后使用；公开配置与上下文路径不做 `expanduser`、`resolve`、`abspath` 或 base 拼接，也不判断相对／绝对，路径形态由调用方负责。
- `AgentConfigBuilder.default()` 从全局默认目录 `~/.agents/agentrig` 读取 `config.json` 并将 `env.home` 设为该目录；`AgentConfigBuilder.load(path)` 从指定蓝图文件原样恢复全部静态字段（包括其中记录的 `env.home`）；无来源 Builder 的 `env.home` 默认为 `~/.agents/agentrig`，调用方也可通过 `builder.env.home(path)` 显式指定。`build()` 将 `env.home` 冻结进 `cfg.env.home` 作为宿主机数据根目录（调用方可据此将 `cfg.env.home / "contexts"` 传给 `AgentContext.save`/`load`/`listContexts`）；派生 1:1 保留 `env.home`。目录不随运行改变。
- `Agent.run`/`stream`/`arun`/`astream(context, prompt)` 只接收 context 与 prompt，并在开始时创建本次唯一 AgentResult、复位常驻 `agent.exe` 的取消状态。调用方错误在追加 Prompt 前抛出，不改动 context；重叠运行抛 RuntimeError。前置 `Serializer.serialize` 校验／投影在向 `context.turns` 追加新 `Prompt` 之前完成：若前置投影失败（例如 `Prompt.files` 缺失、`Prompt.skills` 未注册，或当前上下文对该产品 `UNSUPPORTED`），立即返回 `FAILED` 或 `UNSUPPORTED` 的 `AgentResult`（`added_turn_ids == ()`），**绝不修改或污染 `context.turns`**。一旦前置校验通过并进入执行，运行期失败或取消不删除、不回滚本次已追加的 Prompt、Reasoning、Answer 或 ToolCall；`added_turn_ids` 按 turns 中的稳定 id 精确定位本次增量。AgentResult 不复制这些正文。
- 配置按层校验：`ProviderConfigBuilder.getProvidedModelList`／`verified` 在构建前提供静态网关发现与验证；`HarnessFactory.getProvidedModelList()` 提供产品候选；`AgentConfigBuilder.validate()` 校验纯值、解析唯一 Factory 并调用 `Factory.validate(builder)`，`build()` 先执行同一校验并自动合并 `Factory.getRequiredPaths(env_vals)` 进 `EnvConfig.runtime_paths` 后冻结 `AgentConfig`。Factory.validate 的具体实现 docstring 说明必需配置，错误只列已提供和缺失字段名。Agent 构造取得冻结 cfg 后让同一 Factory 原子创建 Harness 与无状态 Serializer，并构造常驻 `Execution`（`agent.exe`）；运行期 Harness 和 exec 只通过 AgentConfig 取得配置。run 再校验本次上下文与运行条件；执行失败或取消保留对应状态、错误与已有成果。

#### 2.5.3 装配与运行如何连接

Agent 构造时让 Builder 解析当前 harness name 对应的 Factory、执行 `Factory.validate(builder)`、合并 `Factory.getRequiredPaths(env_vals)` 并构建 AgentConfig；随后调用该 `Factory.createHarness(cfg)` 原子创建 Harness 与无状态 Serializer，并拉起常驻 `Execution(cfg)`（`agent.exe`），任一步失败都不得泄露半构造产品或未释放资源。模型候选已经在构建前由 ProviderConfigBuilder 或 Factory 类方法取得，不由运行实例再次发现。Factory 只参与构造，不进入 cfg，也不由 Agent 保存。

Agent 的执行逻辑通过 Harness 协调，产品协议由同产品无状态 Serializer／Context 与具体 Harness 处理。Agent 每次调用传入常驻 `exe`、调用方持有的 context、新建的 result 与可选 `on_turn`。`Harness.run` 是公开模板方法，但普通调用仍经 Agent；Harness 不把 Execution、context 或 result 保存为跨调用成员。每次运行先由 `Serializer.serialize(context, cfg.env.runtime_workspace)` 形成同产品 `HarnessContext`，再进入子类受保护钩子 `Harness._run(execution, productContext, result, on_turn)` 执行；`_run` 在执行中将原生新增输出写入 `productContext` 后即时调用 `Serializer.deserialize(productContext) -> list[TurnContext]` 按游标增量译出新 turn 并经 `on_turn` 推送，`Harness.run` 在 `finally` 兜底再做一次幂等 `deserialize` 补齐任何未消费 turn。在 `stream`／`astream` 中，工作线程只经队列向调用方线程（或事件循环线程）交付 `TurnContext`，由 `Agent` 在调用方线程统一执行 `context.turns.append(turn)` 并立刻 `yield turn`，彻底消除跨线程写 `context.turns` 竞态并保证流中产出与 `context.turns` 为同一实例、同一 `id`。`AgentContext` 的生命周期由调用方管理，不随 Agent 释放。更换 harness name 需派生 Builder 并构造新 Agent。

Harness 将运行正文、错误、产物和终态（`AgentResultStatus`）追加到本次 result；具体 Harness 调用 `execution.execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 并消费返回的 ExecutionResult；`Agent.cancel()` 请求常驻 `agent.exe` 取消当前活动进程。已追加轮次在所有终态下保留，保存对话由调用方另行请求。

调用方显式提供 AgentConfigBuilder 和指导内容；Builder 保存当前生效值，产品默认值由执行包提供，调用方可显式覆盖。沙箱不可用时直接失败，不回退到 host 模式。工具选择和扩展由选中实现检查支持。

#### 2.5.4 调用方边界

调用方选择 harness、模型、工作区、运行模式、环境变量和授权路径，并决定何时创建或复用 AgentContext。AgentRig 不规定调用方的配置来源、任务状态、成果验收或恢复流程。新的执行产品只实现公开 Harness 契约，并由调用方通过 Builder 选择。

### 2.6 接口契约与输入模式

普通调用使用 `with Agent(builder) as agent: agent.run(context, prompt)`（以及 `stream`／`arun`／`astream`），只传 context 与 prompt（支持 `Prompt`、`str`、`(str, files)` 或 `(str, files, skills)`）；路径、模式和模型在构造期由 `cfg` 固定，动态环境变量统一由 `agent.cfg.env` 维护，取消只调用 `Agent.cancel()`。

| 位置 | 输入 | 语义 |
| --- | --- | --- |
| Agent 构造与 `with` | `AgentConfigBuilder`；`__enter__`／`__exit__` | Builder 按 name 解析并校验 Factory、自动合并 `Factory.getRequiredPaths(env_vals)` 进 `runtime_paths` 并冻结 AgentConfig；同一 Factory 原子创建 Harness 与无状态 Serializer，Agent 同时创建常驻 `agent.exe`。`__enter__` 拒绝已关闭／关闭中实例；`__exit__` 调 `close()` 且不吞异常。Config 不保存 Factory，Agent 构造后也不持有 Factory。 |
| 模型 | `ProviderConfigBuilder.getProvidedModelList`／`verified`（静态）、`HarnessFactory.getProvidedModelList`、`builder.model(value)`、`AgentConfig.model()` | provider 与产品 Factory 在构建期提供 ModelSpec；builder 接受选中值并随复制／toBuilder 携带；AgentConfig 是运行期唯一所有者，构造后只读 |
| 上下文入口 | `AgentContext()`、`AgentContext.save(directory)`、`AgentContext.load(id, directory)`、`AgentContext.listContexts(directory)` | 新建直接用 `AgentContext()`；持久化直接由 `AgentContext` 按调用方显式目录路径存取（如 `cfg.env.home / "contexts"`），无需先构造 `Agent`；`save` 通过 `context._run_lock` 拒绝正在运行的上下文并发写盘 |
| `run`／`stream`／`arun`／`astream` | `context`、`prompt` | 装载上下文并先完成结构校验与 `Serializer.serialize` 前置投影，通过后再追加 `Prompt` 并按实际执行顺序追加 `Reasoning`、`Answer` 与 `ToolCall`。前置失败／`UNSUPPORTED` 不污染 `context.turns`；`run`/`arun` 返回权威 `AgentResult`；`stream`/`astream` 以 Turn 完成级实时产出新增 `TurnContext`，末尾产出同一权威 `AgentResult` |
| 单次调用输入与结果边界 | `context`、`prompt`（`Prompt`／`str`／`(str, files)`／`(str, files, skills)`） | `AgentContext` 不保存 environment、cancellation、requiredCapabilities 或产品会话字段。失败、取消或 unsupported 保留已追加轮次；`AgentResult` 以 `AgentResultStatus` 表达状态（无 `error_kind`），以 `context_id` 和 `added_turn_ids` 定位本次 context 增量，具体内容留在 context；流式观测直接复用 `TurnContext`，不单设平行事件类 |

消息与文件通过 PersistContext、Prompt 或其他 TurnContext 子类进入上下文。AgentContext.validate 只检查公共类型、稳定 id 及每个 ToolCall 内部的 call-response 完整性，不读取文件，也不限制用户对 turns 的语义排序；路径存在性和目标产品能否表达当前列表由 Serializer 检查。

调用方按自己的目标解释执行结果，并显式声明其额外路径；产品自身的解释器、可执行文件和包资源由 Factory 声明，不由 exec 按源码位置推断。

根入口导出公共契约时不触发下游加载。Builder build 时才导入 `agentrig.harness`，读取该包 `__all__` 并取得其中明确导出的具体 HarnessFactory；不会扫描私有子模块或按类名猜测产品。默认 name 为 native，其他产品由调用方设置 name。Factory 只创建运行产品，不反向加载下游。下游普通调用只依赖根入口；扩展作者从 harness 包导入抽象工厂与抽象产品合同。

## 3. 类模型与职责

Agent 持有 AgentConfig、当前 Harness 与常驻 Execution（`agent.exe`），调用方直接通过 `AgentContext()` 创建并组织对话。`Agent.run`／`stream`／`arun`／`astream` 创建 utils 中的 AgentResult（`status` 为闭合枚举 `AgentResultStatus`，无 `error_kind`）并复位常驻 `exe` 取消标记；Harness 持有同一 cfg，组合面向同产品的无状态 HarnessSerializer，模板方法 `run` 在每次运行中把 AgentContext 转为 HarnessContext，经受保护钩子 `_run` 消费 ExecutionResult、通过增量 `deserialize(source) -> list[TurnContext]` 按游标推出新增 turn 并更新结果。抽象合同、OpenCode 产品族、Native 产品族和 Execution 的所有权及依赖如下。

类图源码：[Agent、Harness 与 Execution 类图](mmds/agent-class-model.mmd)。

类图列出设计稳定的公开／受保护接口、跨调用保留的成员状态和值对象持久化入口；局部 helper、临时变量和仅为当前实现服务的缓存不进入图。当前代码中与目标设计冲突的旧类型、旧方法或重复持有关系应单独记录，不能为了与现状逐字一致而补回类图。

类图用 `+`、`#`、`-` 分别表示 public、protected（子类覆写）与 private；不单设包内可见 `~`，`AgentResult` 的状态更新方法与 `AgentContext.setRevision` 直接公开为 `+`。方法或属性声明末尾的 `$` 是 Mermaid 的类级（static）标记，本文不再区分 Python `classmethod` 与 `staticmethod`，末尾的 `*` 表示抽象方法。关系中 `..>` 表示依赖，`-->` 表示关联，`*--` 表示组合，`o--` 表示聚合；Agent 到 AgentResult 只使用标为 `«create»` 的依赖，不表示字段、持有或生命周期所有权。

图中实线表示持有引用，虚线表示调用、创建或返回对象。Agent 组合持有 AgentConfig、Factory 创建的 Harness 和常驻 Execution（`exe`，三者生命周期同构）；EnvConfig、ProviderConfig、HarnessConfig(name, options) 与选中的 ModelSpec 是 AgentConfig 的组成部分，Factory 不是。AgentConfigBuilder 组合三个子 Builder，每个子 Builder 均对目标静态字段提供同名 callable 配置方法及私有存储成员；由根 Builder 解析 Factory、统一校验、自动合并 `Factory.getRequiredPaths` 进 `EnvConfig.runtime_paths` 并构建 AgentConfig。Harness 持有同一 AgentConfig，组合拥有同产品无状态 Serializer；HarnessState 是字段类型，不是组合对象。AgentContext 组合 PersistContext 并聚合可编辑有序 turns；PersistContext 必需组合 SystemContext 与 ProjectContext。Prompt、Reasoning、Answer、ToolCall 是显式 TurnContext 子类，Prompt 持有 `content`、`files`、`skills` 并提供 `fromInput` 简易构造。标准 ToolCall 子类（Read／Write／Edit／Grep／Glob／Bash／WebFetch／Subagent）直接保存各自调用与响应字段；EditToolCall 直接保存一条 path／line／before／after 原子修改，同一产品调用的多条修改以相同 call_id 归组。CustomToolCall 以 harness_name 记录所属产品。AgentResult 由 Agent 创建并沿调用链传递，`status` 为闭合枚举 `AgentResultStatus`（无 `error_kind`）；Harness 不组合持有 Execution、AgentContext 或结果。

Agent 直接位于图的顶层。Utils 对应配置值、上下文与 AgentResult／AgentResultStatus；Construction 对应 Builder；HarnessContracts、OpenCodeProduct、NativeProduct、Exec 分别对应抽象工厂／产品合同、两个具体产品族和执行设施。HarnessConfig 只保存 name/options 纯值；Builder 通过公开 Factory 出口校验，Config 不导入执行类型。不存在与 `default` 重合的 `prepare`、Factory 注册表、provider 元数据字段或分散校验 hook。ModelSpec 既表达 provider／Factory 给出的能力，也表达最终选中的 effect，并负责自身显示格式；不存在 ModelConfig 或 ModelEntry。

Builder 拥有全局默认读取（`default`/`getProviderList`）、独立蓝图序列化（`save`/`load`）、Factory 解析与候选校验；ProviderConfigBuilder 静态方法与 HarnessFactory 类方法分别提供两类 ModelSpec 来源。上下文持久化由 `AgentContext.save(directory)` / `load(id, directory)` / `listContexts(directory)` 按显式目录路径完成。具体持久化与模型取得契约见 3.2.1。

### 3.1 调用与完成接口

| 类型／入口 | 接口 | 契约 |
| --- | --- | --- |
| AgentContext | `AgentContext()`、id、revision、persist、可编辑 `list[TurnContext]`、`setRevision(value)`、`save(directory)`、`load(id, directory)`、`listContexts(directory)` | 调用方直接构造并持有的独立实例；turns 的列表顺序就是上下文顺序，可任意增删改排；不含目录状态、资源索引、运行输入或产品会话字段；持久化显式传入目录路径，无需活体 `Agent`；`Agent.close` 不影响实例或其保存文件。 |
| Agent | 构造参数见 2.6；`cfg`、`exe`、`__enter__`/`__exit__`、`copyWorkspace(destination)`、`run`/`stream`/`arun`/`astream`、`tokenUsage`、`cancel()`、`close()` | 持有 AgentConfig、Factory 创建的 Harness 和常驻 Execution（`exe`），不另持 Factory、EnvConfig、ProviderConfig、ModelSpec 或 AgentResult，不兼任上下文文件仓库。支持 `with Agent(builder) as agent:`；构造时由 Builder 解析／校验 Factory、合并所需路径并冻结 cfg，再由同一 Factory 创建产品族并拉起常驻 `exe`；串行调用，每次调用复位取消标记，先通过前置校验与 `serialize` 再追加 `Prompt`，`stream`/`astream` 以 Turn 完成级在调用方线程安全追加并产出 `TurnContext`，末尾产出权威 `AgentResult`；`close` 统一关闭 Harness、`exe` 并释放自有资源。 |
| AgentResult / AgentResultStatus | `status: AgentResultStatus`（`PENDING`/`RUNNING`/`SUCCEEDED`/`FAILED`/`CANCELLED`/`UNSUPPORTED`）、`text`、`error`、`artifacts`、`complete`、`context_id`、`added_turn_ids`、`turns` 及公开更新方法（`markFailed(error)` 不再含 `error_kind`） | utils 层拥有的单次运行记录与闭合状态枚举。Agent 开始调用时创建并在结束时返回／末尾产出；Harness 和调用链更新同一实例。`complete`（`status == AgentResultStatus.SUCCEEDED`）表示模型会话实际到达正常完成态；`added_turn_ids` 精确指出本次追加且最终保留的 TurnContext，`turns` 等于其数量；具体 Prompt、Reasoning、Answer 与 ToolCall（含工具失败/拒权）由调用方从 `AgentContext.turns` 查询。 |
| 普通构造入口 | `Agent(builder)` | 调用方提供 Builder；Agent 负责校验、冻结配置并创建运行产品 |

`JsonValue` 定义于 utils，不依赖调用方领域类型。构造与组合规则见第 2.6 节。调用方自行判断成果是否满足目标。

这些入口是 Python 包内的本地调用。取消是 Agent 常驻 `exe` 上的本地进程控制，不写入 context；实时执行观察通过 `stream`/`astream` 直接接收新增 `TurnContext` 与末尾 `AgentResult`，不设第二套平行事件类。远程执行需要另行设计序列化、取消与服务生命周期，不在当前范围。

### 3.2 Harness 通信契约

| 操作／属性 | 契约 |
| --- | --- |
| `HarnessConfig.name`／`options` | 产品选择和自由 JSON 选项的纯值；未配置全局默认时默认 name 为 native。Config 不引用 Factory。Builder build 时从 harness 包 `__all__` 中解析 `name` 相同的唯一 HarnessFactory 具体子类；缺失或重名失败。 |
| `HarnessFactory.validate(builder)` | 公开类方法，由每个具体 Factory 完整核实安装、可执行性、provider、模型、options 与产品固定规则（含非交互拒绝 `"ask"` 与 `model.effect` 诚实 Fail-Closed 校验）。其 docstring 必须说明所需配置；错误准确列出已提供和缺失字段名，不泄露字段值。不得修改 Builder。 |
| `HarnessFactory.default(builder)` | 公开抽象类方法，由 `acb.harness.default(target=None)` 委托调用。同步写入自身 `harness.name`，显式读取该产品在本机安装的真实默认配置（不跟 `env.home` 走），遵循 ACB 统一覆盖语义允许覆盖 `harness.options`、`model` 与 `provider`（禁止改写 `env`）；无本机配置时明确警告或写入确定性安全默认，不静默伪造模型或凭据。 |
| `HarnessFactory.getProvidedModelList()` | 构建期类方法；返回产品或安装配置提供的 ModelSpec，不创建运行产品，不访问 AgentConfig 子配置。Provider 网关模型由 ProviderConfigBuilder 静态方法负责。 |
| `HarnessFactory.getHarnessOptions()` | 返回可合并到 HarnessConfig.options 的独立 JSON 映射，或以 None 明确表示不支持调用方所需的本机命令能力；它不授予工具权限。 |
| `HarnessFactory.getRequiredPaths(env_vals)` | 无副作用类方法，返回产品自身运行所需的 `(Path, bool)` 原路径白名单（默认空元组）；由 `AgentConfigBuilder.build()` 自动与调用方 `paths` 合并进冻结的 `EnvConfig.runtime_paths`（去重并拒绝读写冲突），不改写调用方原始 `EnvConfig.paths`。 |
| `HarnessFactory.createHarness(config)` | 原子创建同产品无状态 Serializer 和 Harness，并建立组合关系；失败不得返回或泄露半构造对象。Factory 不进入 Config，也不由 Agent 长期持有。 |
| `HarnessSerializer.serialize(context, workspace) -> HarnessContext` | 无状态投影。以 `workspace`（运行期为 `cfg.env.runtime_workspace`）解释 SystemContext／ProjectContext／Prompt 中的相对 Path，并投影 `Prompt.skills`（原生槽位或确定性降级拼接，未注册技能名失败关闭），把 AgentContext 完整投影成同产品 Context；OpenCodeSerializer 产生 OpenCodeContext，NativeSerializer 产生 NativeContext。缺失的默认项目文件静默跳过，调用方显式文件缺失则失败。 |
| `HarnessSerializer.deserialize(source) -> list[TurnContext]` | 无状态增量翻译。按 `source` 内部游标仅翻译自上次调用以来新增的原生项（Reasoning、Answer、标准或自定义 ToolCall），推进游标并返回新译出的 `list[TurnContext]`，天然幂等。不直接写 `AgentContext.turns`（由 `Agent` 在调用方线程统一追加，消除流式并发竞态），也不写入产品会话定位。 |
| `HarnessSerializer.tokenUsage(context, unit)` | 统计该产品实际投影后的上下文；run 与 Agent.tokenUsage 复用同一 Serializer 规则。产品内置提示、工具和原生历史无法准确纳入时返回 None，不用通用估算冒充实际值。 |
| `Harness.state` | 公开只读生命周期状态：READY、RUNNING、CLOSING（关闭失败可重试）、CLOSED、FAULTED（不可恢复故障）。该值与 Harness 生命周期一致，不保存执行正文或任务结果。 |
| `Harness.run(execution, context, result, on_turn=None) -> AgentResult` | 公开模板方法入口。按 `serialize(context, cfg.env.runtime_workspace)` → `_run(execution, HarnessContext, result, on_turn)` → `finally` 兜底幂等 `deserialize` 的顺序管理一次运行；更新并返回传入的同一 AgentResult，不跨 run 保存 execution/context/result。 |
| `Harness._run(execution, context, result, on_turn=None) -> AgentResult` | 受保护抽象钩子，由具体 Harness 实现。消费同产品 `HarnessContext`，驱动原生产品，实时将原生输出写入 `HarnessContext` 并调 `serializer.deserialize` 经 `on_turn` 推出新增 turn，最终按会话实际完成态设置 `AgentResultStatus`（而非仅看 OS 退出码 0）。 |
| `Harness.close()` | 结束 Harness 自身生命周期；运行中拒绝，释放失败进入可重试的 CLOSING，不可恢复故障进入 FAULTED，全部成功后幂等。Serializer 无状态、无需关闭。 |
| `ModelSpec.format() -> str` | ModelSpec 负责把自身渲染为稳定展示字符串；模型显示不是 Harness 职责。 |

模型与工具循环负责工具调度并直接记录 AgentResult。Harness state 不含 timed_out 或 CANCELLING；单次版本探测、HTTP 请求、环境探测或回收可向 `Execution.execute` 传确定性操作超时，Agent 会话不设总运行时限。sandbox 中产品自身所需的解释器、二进制、配置和包资源由 `Factory.getRequiredPaths(env_vals)` 声明并在 `build()` 时自动并入 `EnvConfig.runtime_paths`；`Execution` 仅按冻结白名单做原路径隔离，不做虚拟映射，也不在运行期扩大白名单；host 不执行白名单校验，由 Harness 对可信宿主环境负责。

跨产品命令能力只通过解析出的 Factory.getHarnessOptions() 查询；None 明确表示不支持，空映射表示无需额外选项。调用方需要该能力时必须处理不支持结果；工具授权不由该返回值表达。

### 3.2.1 静态配置管理和模型取得

AgentConfigBuilder 组合 ProviderConfigBuilder、EnvConfigBuilder 与 HarnessConfigBuilder。三个子 Builder 遵循统一规范：对目标 Config 的每个静态字段提供同名 callable（无参读取、传参写入并返回根 Builder）及对应私有存储成员；子 Builder 不各自提供 build，也不独立形成 Config。`AgentConfigBuilder.build()` 按 HarnessConfig.name 解析唯一 Factory、调用 `Factory.validate(builder)`、合并 `Factory.getRequiredPaths(env_vals)` 进 `EnvConfig.runtime_paths`，再统一冻结输入并构造 AgentConfig。`EnvConfig.home`（默认由 `EnvConfig.defaultHome()` 动态解析为 `~/.agents/agentrig`）是 AgentRig 宿主机数据目录的一等静态字段，由 `acb.env.home(value)` 读写并冻结在 `cfg.env.home`（绝不并入沙箱白名单 `runtime_paths`）。`AgentConfigBuilder(source)` 与 `AgentConfig.toBuilder()` 直接 1:1 复制 `home`、`workspace`、`paths`、`env_vals`、`mode`、name、options、model、providers 等纯构建输入，不复制自动合并的产品路径（`runtime_paths`）、运行期动态环境变量（`runtime_env_vals()`）、已解析 Factory 或产品实例。

静态配置读取与持久化明确区分“全局默认配置 `~/.agents/agentrig/config.json`（只读入口，由 `scripts/config.py` 维护）”与“独立 Builder 蓝图文件（全量序列化）”，收口为四个清晰入口：

- `AgentConfigBuilder.default() -> AgentConfigBuilder`：从默认目录 `~/.agents/agentrig` 一次读取并严格解析 `config.json`（顶层允许 `provider_config` 与可选 `default_harness`、`default_model`、`default_options`，均为静态默认，不含运行环境 `env`），返回含默认 `env.home`、`provider` 与可选全局默认项的 Builder；缺失、损坏或格式不符直接报错。
- `AgentConfigBuilder.getProviderList(home=None) -> list[ProviderSpec]`：静态方法，`home=None` 时使用 `EnvConfig.defaultHome()`。校验目标目录下 `config.json` 的顶层字段与 `provider_config` 后返回自包含 `name` 的 `list[ProviderSpec]`；不解析或注入全局 `default_*`，因此默认项损坏不阻断独立 provider 资源读取。
- `builder.save(path) -> None`：将当前 Builder 的**全部**静态字段（`env`：`home`/`workspace`/`paths`/`env_vals`/`mode`；`harness`：`name`/`options`；`provider_config`；`model`）序列化并原子写入调用方显式指定的文件路径 `path`（必填 `str | Path`，非空，不做 `expanduser`/`resolve`）。与 `~/.agents/agentrig/config.json` 及 `env.home` 完全解耦，不修改 `self`。拒绝符号链接或目录目标；必要时创建父目录，采用同目录临时文件 `0600` 权限 + `fsync` + `os.replace` 原子替换。
- `AgentConfigBuilder.load(path) -> AgentConfigBuilder`：从调用方显式指定的文件路径 `path`（必填 `str | Path`，非空，拒绝符号链接与目录）读取并严格解析 Builder 蓝图 JSON（拒绝重复键、非标准 JSON 常量、未知或缺失顶层键及非法字段类型），无损恢复含全部静态字段（`env`、`harness`、`provider`、`model`）的 `AgentConfigBuilder`。

`save(path)` 只校验静态蓝图字段结构（含 `env`、`harness`、`provider_config`、`model` 的纯值形状）；完整产品、安装、模型和 options 校验由 `builder.validate()` / `build()` 完成。若需要磁盘缓存以加速展示模型列表，仅可作为 `~/.agents/agentrig/cache/` 下的纯可丢弃加速提示（best-effort hint），删除后不影响任何构建或运行，且绝不参与 `validate()` 或 `build()` 裁决。

`HarnessConfigBuilder.name(value)` 同时接受产品名 `str` 或 `agentrig.harness.__all__` 导出的具体 `HarnessFactory` 子类（统一存为产品名纯值 `_name`）；有效产品变化时原子清空当前 `options`，同名保留，非法输入不改变状态。`HarnessConfigBuilder.default(target=None) -> AgentConfigBuilder` 接受产品名、具体 Factory 类或省略（使用当前 `_name`），按 Factory.name 核验唯一导出 Factory，并在候选 Builder 上委托 `Factory.default(builder)`；候选必须把 name 同步为 Factory.name，并遵循 ACB 统一的覆盖语义，允许覆盖 `options`、`model` 与 `provider`（`env` 只能读取不能改写）。仅成功时提交这些受控字段，失败或越权修改不改变原 Builder。不调用时保持现有行为不变。

ProviderConfigBuilder 通过 `providers(value)`（私有 `-_providers`，支持 `Mapping[str, ProviderSpec]` 与 `Sequence[ProviderSpec]`）管理 provider 草稿，并提供两个构建期静态方法。`ProviderConfigBuilder.getProvidedModelList(spec) -> tuple[ModelSpec, ...]` 直接接收已校验的 `ProviderSpec` 访问标准 `GET <gateway>/models`，返回只有身份的 ModelSpec，不证明推理能力，结果不写入旁路缓存。`ProviderConfigBuilder.verified(spec, model=None) -> bool` 检查给定 `ProviderSpec` 可达；提供 model 时只核实 provider、api_format、name 的远端身份存在，不验证 effect 能力或传输支持。ModelSpec 自身要求所选 effect 属于自述 effects，具体 Factory 校验能否传输。目标可达但模型身份不存在返回 false；参数、网络、认证或响应格式错误抛出错误，不把自述模型当成远端已经验证。

HarnessFactory 的 `getProvidedModelList() -> tuple[ModelSpec, ...]` 是无实例的类方法，只返回该产品或安装配置提供的模型。ProviderConfigBuilder 和 Factory 返回相同的 ModelSpec 值类型；配置维护者可以比较、展示并选择这些结果。两侧同名候选不能只按 name 合并，至少核对 provider、api_format 与能力字段。Factory 方法不接收 ProviderConfig、EnvConfig 或 AgentConfig，不替 provider 发起网关发现。

ModelSpec 一类两用：provider 或 Factory 发现得到的规格以 `effect=None` 描述能力，`effects` 列出可选推理强度；配置维护者选择强度后得到新的 ModelSpec，`effect` 必须属于 `effects`。context_window、max_tokens 等能力字段随同规格保留。AgentConfigBuilder 接受选中的 ModelSpec 并构建 AgentConfig；AgentConfig 是其运行期唯一所有者。一次发现或验证只证明该次调用的结果，运行时网关随后变化仍按实际执行失败处理，不引入 stale 标志或第二份配置状态。

## 4. 指导、来源与上下文

### 4.1 来源和内容的归属

| 内容 | 所有者 | 协调方式 |
| --- | --- | --- |
| 本次任务与调用方指导 | 调用方 | 作为显式消息和来源提供；执行包不解释调用方字段 |
| 通用运行指导与上游工具使用提示 | 对应的上游实现 | 若需要正文，以同包资源提供并记录来源；不依赖下游提示词目录 |
| 技能发现与项目约定 | 技能提供方、项目与配置维护者 | SystemContext.skills 以 name 索引 `(cue, path)`；ProjectContext 保存正文和文件，不同产品的装载方式由 Serializer 决定 |
| 多轮对话内容 | 调用方持有的 AgentContext | 用户、模型与工具往返按序写入正文；产品原生会话只服务本次 Harness.run 的投影 |
| 原生模型基础提示、原生工具说明 | 对应 harness 产品 | 由具体实现按其原生机制交付，并记录已知的追加与替换限制 |
| 外部文件和证据 | 调用方显式选择 | ProjectContext.files 保存稳定文件，Prompt.files 保存当前轮文件；读取权限仍由 AgentConfig 的路径授权确定 |
| 工具执行限制 | 调用方策略与 exec 机制 | exec 执行文件访问与进程隔离约束，工具执行遵守资源授权 |

AgentContext 组合 persist 与调用方可编辑的 turns，不承载 environment、cancellation、requiredCapabilities、资源索引或产品会话。具体 HarnessSerializer 按产品机制和 workspace 把 persist 与有序 TurnContext 列表投影为产品上下文，再把新增 turn 反序列化回来。运行输出与终态写入 Agent 创建的 AgentResult，不由 AgentContext 承载 observer。

### 4.2 上下文类型与约束

| 类型 | 字段／职责 |
| --- | --- |
| AgentContext | id、revision、persist 与 `list[TurnContext]`；组合 persist、聚合 turns。turns 可使用普通列表操作任意编辑；Context 不建立外部资源索引，也不拥有路径指向的文件。 |
| PersistContext | 常驻上下文，组合必需的 SystemContext 和 ProjectContext。SystemContext 保存 meta、tools 及 `Mapping[str, tuple[str, Path]]` 类型的 skills；ProjectContext 保存 `list[str]` texts 与 `list[Path]` files，构造时默认列入相对路径 AGENTS.md／CLAUDE.md。 |
| TurnContext | 抽象 turn，只有稳定 id 和文档转换合同。Prompt、Reasoning、Answer、ToolCall 都是其子类；一次 run 通常从一个 Prompt 开始，并可按实际执行经过任意数量的 Reasoning、Answer 与 ToolCall。AgentContext 不用额外 run 对象包裹这些元素。 |
| Prompt／Reasoning／Answer | Prompt 保存本次 `content`、`list[Path]` `files` 与本轮引用技能名列表 `list[str]` `skills`；Reasoning 以 ReasoningState 的 full／summary／unavailable 区分产品实际公开的推理正文、摘要或不可用占位；Answer 保存模型可见正文，不隐含“最终答案”语义。 |
| ToolCall | 抽象且完整的 call-response 对，持有协议 `call_id`、终态 `ToolStatus`（`SUCCEEDED`/`FAILED`/`CANCELLED`/`REJECTED`）和可选 `error`。标准子类为 **8 个**：`ReadToolCall`、`WriteToolCall`、`EditToolCall`、`GrepToolCall`、`GlobToolCall`、`BashToolCall`、`WebFetchToolCall`、`SubagentToolCall`；调用参数与响应结果直接作为具体子类字段，不再增加 XxxRequest／XxxResponse 等小类型。`CustomToolCall` 以 `harness_name` 和工具 `name` 纯值标识产品专属工具，并用 Mapping 保存无法归一的调用／响应；不保存 Harness 类型。有效持久化项不允许悬空 call。 |
| 标准工具模板 | `read` 统一 `path`／`offset`／`limit` 与 `content`／`truncated`；`write` 统一 `path`／`content` 与 `existed`／`output`；`edit` 每项直接保存 `path`／`line`／`before`／`after`，同一产品调用的多项以相同 `call_id` 归组；`grep` 统一 `pattern`／`path`／`include` 与结构化 `matches`／`truncated`；`glob` 统一 `pattern`／`path` 与 `matches`／`truncated`；`bash` 统一 `command`／`workdir`／`input` 与 `exit_code`／`stdout`／`stderr`（约定 `input=None` 表示无 stdin，空串 `""` 在跨产品投影中与无 stdin 等价，非空 `input` 或非空 `stderr` 由不支持对应通道的产品诚实报 `UNSUPPORTED`）；`webfetch` 统一 `url`／`format` 与 `content`／`content_type`／`truncated`；`subagent` 采用轻量扁平模型保存 `agent_type`／`description`／`prompt`／`output`／`task_id`。Serializer 应优先映射标准子类，确实无法无损归一时才使用 CustomToolCall。 |
| HarnessSerializer／HarnessContext | 每个 Harness 组合持有同产品 Serializer。`serialize` 接收 `AgentContext` 和 `workspace`（运行期为 `cfg.env.runtime_workspace`），投影 `persist`、`turns` 及 `Prompt.files`/`skills` 为 `OpenCodeContext` 或 `NativeContext`；`_run` 只消费该产品 Context；`deserialize(source) -> list[TurnContext]` 按游标增量译出新增 `Reasoning`／`Answer`／`ToolCall`，幂等可重复调用。产品 Context 是明确类型，不建立跨产品 Serialized DTO。 |

Path 字段只记录调用方给出的路径形态，不携 digest、size 或隐式 base。相对 skill／project／Prompt 文件由 Serializer 以 `cfg.env.runtime_workspace` 为基点解释；绝对路径保持原形。`Prompt.skills` 中的技能名必须存在于 `persist.system.skills` 中（未注册技能名在 `serialize` 时失败关闭）；产品有原生槽位时优先写入原生槽位，无原生槽位时由对应 Serializer 确定性地将已解析的文件路径与技能引用拼接进本轮投影文本。ProjectContext 默认列入的 AGENTS.md／CLAUDE.md 缺失时静默跳过，调用方显式加入的必需文件缺失、非普通文件或产品无法表达时明确失败。路径声明不自行创造权限，实际可见范围仍由 `EnvConfig.runtime_workspace`／`runtime_paths` 决定。

AgentContext.validate() 只维护公共类型、稳定 id 和 ToolCall 对内完整性，不读盘检查文件，也不判断产品可表达性。用户可以构造目标产品无法表达的 turn 顺序，所选 Serializer 必须在 serialize 前明确拒绝，不能静默改序、删项或降级成伪造文本。

AgentContext 不设 base。调用方直接通过 `AgentContext()` 创建并编辑 persist 和 turns，不再通过 always-on section、Entry role、TurnView、资源 id map 或每轮 retain/drop 规则间接表达上下文。列表编辑可以暂时产生不完整状态；`context.save(directory)`、`tokenUsage` 和 `run` 在边界重新校验结构，Serializer 再校验文件和产品投影。

`agent.tokenUsage(context, unit="tokens") -> int | None` 复用所选 Serializer 的产品投影规则，并使用 `cfg.env.runtime_workspace` 解析相对路径；能对实际投影可靠计数时返回整数，模型、媒体、产品内置提示或原生历史无法准确纳入时返回 None。`tokenUsage` 在 Agent 运行中拒绝（使用 Agent 空闲锁）。上下文持久化直接通过 `context.save(directory)`、`AgentContext.load(id, directory)` 与 `AgentContext.listContexts(directory)` 按显式目录路径完成（例如传入 `agent.cfg.env.home / "contexts"`），无需先构造 `Agent`；`run` 不自动保存。`save` 通过 `context._run_lock` 拒绝正在被任何 Agent 执行中的上下文并发落盘；目录权限 0700、文件权限 0600，写入采用同目录临时替换；不保存文件句柄。同一目录被多个进程共享时，并发 `save` 仍可能竞争同一文件；revision 检查不能消除同时读改写的时间窗，调用方须自行串行化。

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
    R->>S: serialize(candidate, cfg.env.runtime_workspace)
    alt 前置投影失败或不支持
        R->>Q: 记录 FAILED／UNSUPPORTED (context.turns 保持不变)
    else 前置投影通过
        S-->>R: OpenCodeContext／NativeContext
        R->>Q: markRunning() (调用方线程安全追加 Prompt 到 context.turns)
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
                R->>S: deserialize(OpenCodeContext) [按 part.id 游标增量翻译]
                S-->>R: 新增 list[TurnContext]
                R-->>A: on_turn(turn) 经队列交调用方线程追加并 yield
            end
            O-->>X: 退出状态
            X-->>R: ExecutionResult
            opt 兜底核对（opencode export 按 part.id 幂等合并）
                R->>X: execute(opencode export, bounded timeout, env=overlay)
                X-->>R: ExecutionResult
                R->>P: 合并校验完整会话与 finish 终态
            end
        else NativeHarness
            loop 按模型响应继续，直到结束、取消或失败
                R->>X: execute(HTTP worker argv, request JSON)
                X->>M: POST /chat/completions（通过 stdin 传入请求数据）
                M-->>X: HTTP 响应
                X-->>R: ExecutionResult
                R->>R: 校验 choice、content、tool_calls 与响应结束原因
                R->>P: 追加原生 assistant 消息
                R->>S: deserialize(NativeContext) [增量译出 Reasoning / Answer]
                S-->>R: 新增 list[TurnContext]
                R-->>A: on_turn(turn) 推出
                opt 工具请求
                    R->>R: 校验 allowedTools 与 argv／input
                    R->>X: execute(argv, stdin=input)
                    X->>T: 在工作区按已授权权限执行命令
                    T-->>X: stdout／stderr／returncode
                    X-->>R: ExecutionResult
                    R->>P: 追加原生 tool 结果
                    R->>S: deserialize(NativeContext) [增量译出完整 ToolCall]
                    S-->>R: 新增 list[TurnContext]
                    R-->>A: on_turn(turn) 推出
                end
            end
        end
        R->>S: deserialize(HarnessContext) [finally 幂等收尾，补齐未消费 turn]
        S-->>R: 剩余 list[TurnContext]（正常路径为空）
        R->>Q: 按会话真实完成态记录 AgentResultStatus
    end
    R-->>A: 返回同一个 AgentResult
    A->>Q: 记录 context id 与本次新增 turn ids
    A-->>D: 返回或在流末尾 yield 同一权威 AgentResult
    D->>D: 解释执行结果并决定后续动作
```

OpenCodeSerializer 与 NativeSerializer 各自无状态地产生同产品 Context；Harness 的 `_run` 接收 Agent 常驻的同一个 `Execution`（`agent.exe`），只读写该产品 Context，运行中与结束时均由同一个 Serializer 通过增量 `deserialize(source) -> list[TurnContext]` 按游标译出新增 turn 并经 `on_turn` 推送，由 `Agent` 在调用方线程（或事件循环线程）安全执行 `context.turns.append(turn)` 并在 `stream`／`astream` 中立刻产出（Turn 完成级粒度）。NativeHarness 通过 Execution 启动 HTTP 请求子进程和 `run_command`；OpenCodeHarness 通过 `execute(..., env=..., on_stdout=...)` 传入单条命令级的 `OPENCODE_CONFIG_CONTENT`（自包含投影 `provider.<p>.models`，含 `apiKey`、`limit` 与可重建的推理强度 `variants`，不污染常驻环境变量），并用 import／run／export 在一次 `Harness.run` 内投影完整托管上下文，原生 session id 不写入 AgentContext。ExecutionResult 只描述一条底层命令，具体 Harness 负责按会话实际完成终态将产品语义写入同一个 `AgentResult`（`AgentResultStatus`）。异常与取消同样经过 `finally` 幂等反序列化保留已经产生的内容；常驻 Execution 持续至 `Agent.close()` 时统一关闭。

### 5.2 系统工具的最小职责

系统工具需要明确可调用名称、说明、参数约束、实际执行与反馈。模型提出调用后，由调度端检查名称与参数并执行，实际结果再回到模型历史。工具定义描述可调用能力，执行结果同时进入模型历史（`ToolCall`）和本次 AgentResult；产品私有事件不形成另一套公共事件协议。

NativeHarness 只提供 `run_command`：

- `allowedTools` 默认空；没有授权时请求中不发送工具定义，模型即使请求也不会执行。
- 工具参数只接受 `argv`（非空数组，`argv[0]` 非空，后续字符串可为空，所有项不含 NUL）和 `input`（字符串）；不接受 cwd、环境或其他字段。
- 单次模型响应可以包含多个合法工具请求；Native 按响应顺序执行，并把每个完整 call-response 对依次写入公共 Context。后续序列化使用协议合法的顺序 assistant/tool 对，不要求恢复原生 assistant message 内的分组。
- 命令在 `cfg.env.runtime_workspace` 执行，使用已校验的 `argv` 和 `input`，调用 `Execution.execute(argv, stdin=input)` 且不传总 timeout；不经过 shell，不允许工具自行扩大资源范围。
- 未授权、未知或参数无效的调用作为工具反馈返回，不启动进程；非零退出是正常工具结果，只有进程基础设施失败或取消才停止当前运行。
- 工具反馈进入模型历史，只有显式允许的工具才出现在请求定义中。OpenCode 的工具协议由原生产品定义，Native 的工具协议由 NativeHarness 定义。

Native 的模型响应、工具请求、工具结果和 HTTP 请求数据仅在具体实现内部处理。模型请求和 `run_command` 都通过 Execution 执行；sandbox 由后端按 `cfg.env.runtime_paths` 原路径白名单落实隔离，host 用于显式选择的可信本地开发，不提供隔离。HTTP 请求子进程的 API key 只从 provider_config 读取并写入 stdin 请求，不进入该子进程的环境变量。

### 5.3 exec 的独立接口

| 类型 | 字段／操作 |
| --- | --- |
| EnvConfig | 冻结用户配置字段（与 `EnvConfigBuilder` 1:1 同名同义）：`home`（默认 `~/.agents/agentrig`，不进入沙箱白名单）、`workspace`、`paths`、`env_vals`、`mode`；运行期实际生效状态：`runtime_workspace`、`owns_workspace`、`runtime_paths`（已合并 `Factory.getRequiredPaths`）、`runtime_env_vals()` 及线程安全变更方法 `setEnv(key, value)`、`updateEnv(values)`、`unsetEnv(key)`；由 AgentConfig 持有，不写入 `config.json` |
| Execution | 构造接收 AgentConfig，与 Agent 生命周期同构（暴露为 `agent.exe`），**不持有任何环境变量或配置状态**；`execute(argv, stdin="", timeout=None, env=None, on_stdout=None, on_stderr=None)` 实时读取 `cfg.env.runtime_workspace`／`runtime_paths`／`runtime_env_vals()`（叠加单条命令 `env` 覆盖），支持边读管道边触发 `on_stdout`/`on_stderr` 回调；提供 `cancel()`、`resetCancellation()` 与 `close()`；同一实例拒绝重叠命令。 |
| ExecutionResult | 一条命令的不可变 status、returncode、stdout、stderr、error；status 为 exited／timed_out／cancelled／failed，timed_out 只用于有界命令，不成为 Agent 状态。 |

公共路径入口接受 `str | Path`，按 `isinstance(value, (str, Path))` 校验后使用 `Path(value)`。相对路径、绝对路径与 `~` 均保留调用方给定的形态。

`cfg.env.runtime_workspace` 是唯一工作目录，在 sandbox 中天然可读写。`cfg.env.runtime_paths` 按原路径授予额外权限：`(Path("/config/model.json"), False)` 授予单文件只读权限，`(Path("/data/out"), True)` 授予目录读写权限。**本项目只做原路径白名单隔离，不做虚拟映射**；exec 不建立 source→target 映射，不创建隐藏 HOME／TMP／context／session 目录，也不隐式开放父目录。host 使用宿主访问权限。

`EnvConfig.env_vals` 是构造时冻结的初始环境变量映射；`EnvConfig` 内部另持一份带锁的运行期可变环境变量表（`sandbox` 模式从 `env_vals` 与最小安全实现值初始化，`host` 模式从当前进程环境副本叠上 `env_vals` 初始化，绝不修改宿主 `os.environ`），即使底层 `bwrap` 按单次子进程启动，常驻环境状态也跨 `execute` 与 `run` 持续保留。调用方通过 `agent.cfg.env.setEnv`／`updateEnv`／`unsetEnv` 动态调整该常驻环境，`Execution` 每次调用时从 `cfg.env.runtime_env_vals()` 读取最新快照，单条命令还可通过 `exe.execute(..., env=...)` 做不污染常驻环境的局部覆盖。`EnvConfig.mode` 只能是 `host` 或 `sandbox`。

`Agent.copyWorkspace(destination)` 将 Agent 自有临时工作区（`owns_workspace=True` 时的 `runtime_workspace`）的整棵文件树复制到指定位置。使用调用方的工作区或尚无临时工作区时，该方法发出警告并返回。

执行隔离采用显式白名单：调用方在 Builder 中声明额外材料与客户端路径；`build()` 解析出所选 Factory 后自动调用 `Factory.getRequiredPaths(env_vals)` 将产品自身所需的解释器、二进制和包资源原路径合并进 `EnvConfig.runtime_paths`（`EnvConfig.paths` 原样保持调用方声明）。冻结后 `Harness` 与 `Execution` 不再增加路径，也不按源码位置推断。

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
    Running --> Ready: SUCCEEDED／FAILED／CANCELLED／UNSUPPORTED；活动进程已回收
    Ready --> Closing: close 或 with 退出开始释放
    Closing --> Closing: 释放失败；close 重试
    Closing --> Closed: Harness、Execution 与自有资源全部释放
    Closed --> Closed: close 幂等
```

`Agent(builder)` 构造成功后即持有冻结的 `AgentConfig`、`Harness` 和常驻 `Execution`（`agent.exe`），支持 `with Agent(builder) as agent:` 上下文管理（`__enter__` 拒绝已关闭或 `CLOSING` 实例；`__exit__` 调用 `close()` 且返回 `False` 不吞异常）。`Agent.run`／`stream`／`arun`／`astream(context, prompt)` 使用调用方传入的 context，在开始时创建本次唯一的 `AgentResult`、规范化 `Prompt` 并复位 `exe` 的取消标记，再把常驻 `exe`、context、result 与可选 `on_turn` 交给 `Harness.run`。工作线程只发布完成 turn；同步流阻塞等待线程安全队列，异步流通过 `loop.call_soon_threadsafe` 通知 `asyncio.Queue`，由调用方线程或事件循环线程追加 turns 和产出结果，不做定时轮询。流自然耗尽会完成并产出 `AgentResult`；显式 `close()`／`aclose()` 已开始但未完成的流会请求取消并等待收尾。单独 `break` 不保证关闭仍被引用的迭代器；可能提前退出时使用 `contextlib.closing`／`aclosing`。等待异步调用的任务收到 `CancelledError` 时也请求取消并等待收尾。Harness 不跨调用保存 execution、context 或 result 引用。所有终态均保留已追加轮次与常驻 `exe`。`Agent.cancel()` 设置常驻 `exe` 的取消请求并终止当前活动进程；即使尚未启动进程，本次运行随后的 execute 也必须观察到该请求，直到下一次调用复位。运行中拒绝重叠调用或 `close`。

关闭流表示主动放弃结果：收尾保留 turns 并释放锁，但不产出最终 `AgentResult`。若需要权威的 cancelled／failed 结果，应调用 `agent.cancel()` 并继续消费到流末的 `AgentResult`；`closing`／`aclosing` 用于有意放弃结果的提前退出。

临时工作区与常驻 `exe` 跨调用保留。调用方可在关闭前用 `copyWorkspace(destination)` 导出内容。`Agent.close()` 依次关闭 `Harness`、常驻 `exe` 并调用 `AgentConfig.close()` 释放配置自有资源；调用方的工作区、上下文和持久化文件保留。释放失败时抛出错误，保留未释放资源的句柄与关闭进度，禁止新的调用；再次 close 继续释放剩余资源，已释放部分不重复释放。全部释放成功后进入 closed，后续 close 幂等；GC／finally 仅作尽力兜底。

直接调用 `builder.build()` 的调用方拥有返回的 `AgentConfig`，须调用 `cfg.close()` 或使用 `with builder.build() as cfg:` 确定性释放其自有临时工作区。`AgentConfig.close()` 成功后幂等，关闭后的 `cfg.env.runtime_workspace` 不可访问；释放失败保留资源与可重试状态。上下文管理器退出时调用 close，不吞异常，已关闭配置不能再次进入。`Agent(builder)` 内部构建的配置由 Agent 独占生命周期，调用方不得单独关闭 `agent.cfg`；构造回滚和正常关闭均由 Agent 调用该配置的公开 close。

## 6. 两个实现与会话边界

### 6.1 OpenCode：原生接入

调用方把 `harness="opencode"` 写入 Builder；build 从 harness 包 `__all__` 解析 OpenCodeHarnessFactory，由其 validate(builder) 核实静态产品配置并冻结 AgentConfig，再由 createHarness(config) 原子创建 OpenCodeSerializer 与 OpenCodeHarness。构建前，ProviderConfigBuilder 从配置网关发现 provider 模型；调用方在受信任 host 配置阶段可显式调用 OpenCodeHarnessFactory.getProvidedModelList()，它运行有界的 `opencode models --verbose`，从 provider、AI SDK adapter、variants、context limit 与 output limit 映射 ModelSpec。初始映射只接受 `@ai-sdk/openai` → ApiFormat.OPENAI 与 `@ai-sdk/openai-compatible` → ApiFormat.OPENAI_COMPATIBLE，其他 adapter 候选被跳过，不影响同一目录中可表示模型的发现。sandbox Builder 的 default/validate 不直接启动产品进程：本机模型发现跳过，版本探测延后到 Harness 使用 `Execution` 的运行阶段。选中的 ModelSpec 随 AgentConfig 固定，effect 映射为 `--variant`。workspace、paths 与 env_vals 来自应用运行输入。已核验 OpenCode 1.19.4 CLI；其他版本及 HTTP／SDK 接入另行验证。

OpenCodeHarnessFactory.validate(builder) 检查可执行文件、provider／模型一致性、options、`model.effect` 诚实透传能力及非交互权限规则（直接拒绝 `"ask"`）；host 模式在构建期执行有界版本探测，sandbox 模式不直接启动产品进程，版本探测由 OpenCodeHarness 在 `Execution` 隔离内完成。`OpenCodeHarnessFactory.default(builder)` 遵循 ACB 统一覆盖语义：成功返回时同步 `harness.name("opencode")`，并显式清空 `provider`（`builder.provider.providers({})`）以切换到 OpenCode 原生本机配置，再覆盖写入本机解析出的 `options` 与 `model`（若调用方想在 OpenCode 默认配置上使用自定义 provider 与模型，按覆盖语义在其后继续链式调用 `.provider.providers(...).model(...)` 即可）。具体读取路径：host 模式以宿主环境叠加 Builder `env_vals`，sandbox 模式只使用显式 `env_vals`，从该唯一发现环境中的 `OPENCODE_CONFIG` 或 XDG／HOME 定位 `opencode.json`，将可读到的 agent 与非交互合法权限注入 `options`；host 模式复用同一环境与所选可执行文件发现并匹配 `model`/`variant`，sandbox 模式跳过产品进程型模型发现并告警、将 `model` 设为 `None`。`OpenCodeHarnessFactory.getRequiredPaths(env_vals)` 声明 `opencode` 可执行文件及显式 `OPENCODE_CONFIG`／`OPENCODE_DB` 所需原路径，并在 `build()` 时自动合并进 `EnvConfig.runtime_paths`。不存在 `prepare` 或分散的配置 hook。OPENCODE_CONFIG 与 OPENCODE_DB 可由应用运行环境提供，不写入 Agent 配置；配置歧义交给 OpenCode 原生处理。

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

ModelSpec 不保存任意原生 variant 正文。显式 provider overlay 只把 `none`、`minimal`、`low`、`medium`、`high`、`xhigh` 重建为 `{"reasoningEffort": effect}`，其他 effect 失败关闭；未配置 provider 时，Factory 自 OpenCode 原生 catalog 取得的 effect 由 `--variant` 交给产品按原生配置解析。

OpenCodeSerializer 以 `cfg.env.runtime_workspace` 解析 AgentContext.persist、可编辑 turns、Prompt.files 与 Prompt.skills，并投影为 OpenCodeContext。OpenCodeHarness 通过 `opencode import` 建立本次原生会话，以 `opencode run --format json --thinking --dir <workspace> --session <sessionID> <message>` 执行并通过 `on_stdout` 逐行接收 Step/Part 完成级 NDJSON，增量译出 `TurnContext`。权威 export 必须包含每个已消费的流式 `(message_id, part_id)`，且内容深相等；缺失或不一致使结果失败，但保留已产出的 turns。仅在 export 出现的完成部件增量译出，后续非法部件不抹去已译前缀；同时核验会话真实完成态。原生 session id 只属于 OpenCodeContext 和本次 Harness.run，不写入公共 Context。append／replace 等产品选项只能改变具体投影，不能绕过完整上下文合同。

比较采用 JSON 结构相等：数值按 JSON number 类别比较，布尔值与数字区分。后续 part 或 message 非法时，先增量译出有效前缀到 context 和 `AgentResult.text`，再报告失败。标准 ToolCall 按可表达的语义请求与结果归一，不要求重建 OpenCode 展示型 title 或已知 UI metadata；例如 1.19.4 的 `write.metadata.exists` 映射到 `WriteToolCall.existed`，webfetch 的 content type 从 `"<url> (<content-type>)"` title 取得，task 的 `metadata.sessionId` 映射到 `SubagentToolCall.task_id`。`bash.timeout`、`edit.replaceAll=true`、task 续跑参数、失败结果中的部分输出、未知 state／metadata 扩展及顶层 metadata 等无法由标准类型无损表达时，使用 CustomToolCall 保留原始值。

主要命令为 `opencode import <context-file>`、`opencode run --format json --thinking --dir <workspace> --session <sessionID> <message>` 与 `opencode export <sessionID>`；产品选项可增加 `--agent`，模型增加 `--model`，选中 `effect` 映射 `--variant`。Prompt content 使用 `run [message..]` 的位置参数，不依赖 TUI 或未声明的 stdin 行为。版本探测和导入／导出等确定性操作可向 Execution.execute 传有界 timeout，模型会话不传总 timeout。非零退出、顶层 `error` 事件、非法 JSON、会话导出失败，以及**会话未正常到达完成终态**（例如在 `info.finish == "tool-calls"` 且末尾落点为失败／被拒 `tool` 处中止，无后续恢复）均必须按 `AgentResultStatus.FAILED` 处理；中间工具失败后模型恢复并最终到达 `info.finish == "stop"` 的会话保持 `SUCCEEDED`。

V1 permissions 为 allow／deny 字符串或原生对象（1.19.4 CLI 不接受 V2 action/resource/effect 数组）；**本包为纯非交互执行环境，`validate()` 直接拒绝 `"ask"`；调用方未显式声明 `permissions` 时默认注入 `"deny"`，传入映射时自动以 `{"*": "deny"}` 兜底，绝不静默继承宿主交互式 `"ask"`，也绝不默认放开 `"allow"`**。配置校验检查结构；运行检查核验版本、权限与环境。模型服务自身请求超时由原生配置处理，本接入不自动重试。

具体产品接受显式设置、路径、资源和环境；下游应用把自身配置转换后写入 Builder，产品选择由 Builder 解析 Factory。OpenCode 版本限定的调查材料见 `docs/research/`。

OpenCodeSerializer 按 AgentContext.turns 的当前列表顺序投影；某个 TurnContext 无法被产品无损表达时明确失败。一次运行成功、失败或取消后，已译出／导出的新增 Reasoning、Answer 和完整 ToolCall 按原生顺序保留，不只保留最终文本；无法无损重放为标准子类的工具使用 `CustomToolCall`。OpenCode 原生数据库是运行设施，不取代调用方持有的 AgentContext。

### 6.2 Native harness：最小 OpenAI-compatible 实现

NativeHarnessFactory 是 name 为 native 的具体抽象工厂，独立 Builder 在未配置全局默认时默认选择它；Factory 原子创建 NativeSerializer 与 NativeHarness。NativeSerializer 把 AgentContext 投影为 NativeContext，NativeHarness 复用公共运行生命周期和 exec，处理非流式 chat completions 与工具往返，每完成一轮模型响应或工具调用即把原生消息写入 `NativeContext` 并调用增量 `deserialize(native_context)` 经 `on_turn` 推出新增 turn；共享 AgentResult 由整条调用链直接更新。

NativeHarnessFactory.validate(builder) 直接核实 provider、模型、options、`model.effect` 透传支持、当前解释器和 transport 资源。provider 配置必须存在，provider 与模型的 api_format 都必须是 ApiFormat.OPENAI_COMPATIBLE；不通过 `provider_required`／`provider_id` 元数据或分散 hook 间接声明。解释器固定为当前进程 `sys.executable`，标准库、动态库、SSL 证书与 `transport.py` 路径由 `NativeHarnessFactory.getRequiredPaths(env_vals)` 声明，并在 `build()` 时自动合并进 `EnvConfig.runtime_paths`，无需调用方手工填写。gateway 追加 `/chat/completions`，api_key 作为 bearer token。模型由 `ProviderConfigBuilder.getProvidedModelList` 在构建前发现并验证；NativeHarnessFactory 没有额外模型时返回空元组。模型构造后固定，effect 映射为请求的 `reasoning_effort` 字段。Agent 静态文档不保存 executable 或 config_file；options 来自运行 Builder 的 HarnessConfig：

Native 的有界 HTTP worker 和 OpenCode 的版本探测在超时或非零退出时，将可安全报告的超时／退出码事实保留在 `AgentResult.error`；不暴露 stderr 或原始响应。

| 设置 | 契约 |
| --- | --- |
| provider | 必需；provider_config 中必须存在当前 ModelSpec.provider 指定的条目。gateway 必须是绝对 HTTP／HTTPS URL，不能含用户信息、查询、片段或控制字符；请求地址追加 `/chat/completions`。 |
| provider.api_format | 必须是 `openai-compatible`；`openai` 及未知格式在静态校验时拒绝。 |
| provider.api_key | 必填字符串，作为 HTTP bearer token；不从 environment、config_file 或宿主外部 auth 读取。 |
| 解释器 | 固定使用当前进程 `sys.executable`，标准库、动态库与 `transport.py` 路径由 `NativeHarnessFactory.getRequiredPaths(env_vals)` 声明并在 `build()` 时自动并入 `runtime_paths` 白名单。 |
| workspace、paths、env_vals | 来自应用构建输入；运行期动态环境变量通过 `agent.cfg.env`（`setEnv`／`updateEnv`／`unsetEnv`）维护。 |
| requestTimeout、allowedTools | 从 `HarnessConfig.options` 读取；未配置时默认 60 秒单次 HTTP 超时和空工具授权。`requestTimeout` 只约束单次 HTTP 请求，`allowedTools` 是显式授权的工具名列表。 |

模型请求只支持非流式 OpenAI-compatible chat completions。NativeSerializer 从 AgentContext 生成 NativeContext，其中包含产品私有 messages、工具定义、游标和本次投影信息；私有 JSON 不进入公共 Context 根。每轮请求复用同一 NativeContext。响应缺少完整 choice、合法 finish reason 或工具调用结构时直接失败，不自动重试。无 tool_calls 的最终响应必须有非空白 content；带一个或多个合法 tool calls 的中间轮 content=None 合法，工具结果按请求顺序进入 NativeContext 并经增量 `deserialize` 译出。

协议失败仍返回 failed；响应中可独立验证的 assistant 推理和文本会被译出并保留，格式错误或无法验证的工具调用绝不执行。

HTTP 传输模块为 `agentrig/harness/native/transport.py`，只使用标准库，由常驻 `agent.exe` 作为 `python -I` 子进程启动；请求数据经 stdin 传入，stdout 只返回一个 JSON 结果，HTTP 错误不回显响应体或认证头。模型请求和 `run_command` 始终通过同一个 Execution 执行：sandbox 按 `cfg.env.runtime_paths` 原路径白名单实施隔离（不做虚拟映射），host 用于显式选择的可信本地开发，不提供隔离。

NativeHarness 作为具体运行实现，只从冻结的 `EnvConfig.runtime_workspace`／`runtime_paths` 取得 sandbox 工作范围。当前 Python 解释器、标准库／动态库路径、`transport.py` 与所需库文件由 `NativeHarnessFactory.getRequiredPaths(env_vals)` 在 `build()` 期间自动并入 `EnvConfig.runtime_paths`。工作目录只来自 `EnvConfig.runtime_workspace`。sandbox 校验原路径白名单，host 不执行白名单校验；冻结后 Harness 和 exec 都不再增加、推断或虚拟投影路径。

Harness 从调用方持有的 AgentContext 读取托管历史；同一 Agent 和同一 context 的重叠运行在模型请求前拒绝。对话保存由调用方显式调用 `context.save(directory)` 完成，Native 不建立公共产品会话字段；模型和工具的私有 JSON 只属于 NativeContext。

已保存供 Native 使用的 provider 设置时，按以下方式运行。`paths` 只需包含调用方自己的任务材料或客户端路径，Native 自身的解释器、依赖及传输模块路径由 `build()` 自动合并进 `runtime_paths`。

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, ProviderConfigBuilder

builder = AgentConfigBuilder.default().harness.name("native")
builder.env.workspace(Path("/project")).env.paths(paths).env.mode("sandbox")
spec = builder.provider.providers()["my-provider"]
models = ProviderConfigBuilder.getProvidedModelList(spec)
builder.model(models[0])
with Agent(builder) as agent:
    result = agent.run(AgentContext(), "检查项目并报告结果")
```

OpenCode 同样从 provider_config 读取 gateway／api_key 并自行组织自包含原生配置：

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext, ProviderConfigBuilder

builder = AgentConfigBuilder.default().harness.name("opencode")
builder.env.workspace(Path("/project"))
spec = builder.provider.providers()["my-provider"]
models = ProviderConfigBuilder.getProvidedModelList(spec)
builder.model(models[0])
with Agent(builder) as agent:
    result = agent.run(AgentContext(), "检查项目并报告结果")
```

`builder.harness.name(value)` 支持产品名称或已导出的具体 Factory 类，未配置全局默认时独立 Builder 默认为 native；`options(value)` 保存产品自由 JSON 选项；`builder.harness.default(target=None)` 显式读取目标产品本机安装默认配置并注入 Builder。provider 配置通过 `AgentConfigBuilder.default()`、`getProviderList(home=None)`、`load(path)` 或来源 AgentConfig 取得。Builder 的嵌套写入方法返回 root，可在 env 与 harness 之间继续链式设置。更换产品时从现有 builder 派生新 builder、修改 name 并重新构造 Agent。示例通过 env.mode 指定 sandbox 边界，要求本机 Linux 命名空间与 bwrap；受信任的本地开发可显式设置 host，但 host 不提供隔离。

### 6.3 上下文连续性

AgentContext 承载调用方托管的 persist 和 turn 历史；连续调用复用同一实例，跨进程加载显式调用 `AgentContext.load(id, directory)`。OpenCode 的原生 session 只在一次 run 内用于 import／run／export，NativeContext 则直接承载模型历史；二者都不向 AgentContext 增加产品定位字段。

`AgentContext.save(directory)`／`load(id, directory)`／`listContexts(directory)` 只保存、加载和列举托管上下文，不表示调用方任务已完成，也不恢复任何应用状态。调用方修改 persist 或 turns 后，下一次 Serializer 按当前列表重新投影；需要另一份工作基础时，调用方创建或加载另一个 AgentContext。

## 7. 边界与扩展点

上游执行包的责任边界如下：

- `agentrig` 包包含 agent、harness、exec 三个职责分区，包内执行依赖为 agent → harness → exec；Builder 在 build 时导入 harness 包的公开 Factory 集合，不扫描私有子模块。
- `Agent(builder)` 持有所选 Harness 与常驻 `Execution`（`agent.exe`），支持 `with` 上下文管理与 `run`／`stream`／`arun`／`astream`；调用方通过 `AgentContext()` 提供消息、指导与材料。
- 指令与上下文来源由调用方通过公开接口交付。
- Harness 只通过 AgentConfig 取得配置和资源，组合拥有同产品 Serializer；exec 只处理显式声明的路径与资源。
- 未指定 workspace 时由执行设施创建 Agent 专属临时工作区（`cfg.env.runtime_workspace`），跨 run 保留至 close，产物通过 `Agent.copyWorkspace(destination)` 导出；额外材料和客户端路径由调用方在 Builder 中显式声明，产品自身必需的解释器、二进制和包资源由 `Factory.getRequiredPaths(env_vals)` 在 `build()` 时自动合并进 `EnvConfig.runtime_paths`（仅做原路径白名单，不做虚拟映射）。
- Native 产品由 NativeHarnessFactory 创建 NativeHarness／NativeSerializer，提供非流式 OpenAI-compatible 请求和 run_command，历史由调用方 context 持有。

扩展边界：

- **新 harness 产品族**：实现一个具体 HarnessFactory、Harness、无状态 HarnessSerializer 和 HarnessContext，并在 `agentrig.harness.__all__` 明确导出 Factory。Factory.name 必须唯一；`validate(builder)` 完整核实产品配置（含非交互拒绝 `"ask"` 与 `model.effect` 诚实校验），`default(builder)` 显式读取该产品本机真实默认配置并注入 `builder`，`getProvidedModelList()` 返回产品候选或空元组，`getHarnessOptions()` 表达调用方可合并选项，`getRequiredPaths(env_vals)` 声明产品所需原路径白名单并由 `build()` 自动合并进 `runtime_paths`，`createHarness(config)` 原子创建匹配无状态 Serializer／Harness。Harness 只实现受保护 `_run(execution, productContext, result, on_turn=None)`；Serializer 实现带 workspace 的 `serialize`、按游标增量返回 `list[TurnContext]` 的 `deserialize` 和 `tokenUsage`。provider 网关发现由 `ProviderConfigBuilder` 静态方法负责，返回模型使用公共 ApiFormat；不存在产品注册表、名称映射表、provider 元数据字段或分散校验 hook。
- **Native 工具**：在 native 工具定义与校验中加入已知名称，并由 `allowedTools` 显式授权；工具调用与模型响应的 JSON 由具体实现内部处理。
- **Native 传输**：HTTP worker 通过 Execution 子进程运行，requestTimeout 只约束单次 HTTP；更换传输遵守 ExecutionResult 与共享 AgentResult 的映射边界。
- **Agent 配置与上下文持久化**：Builder 按 3.2.1 通过 `default()` 与 `getProviderList(home=None)` 读取全局默认配置（`~/.agents/agentrig/config.json`，含 `provider_config` 与可选全局默认，由 `scripts/config.py` 维护），通过 `save(path)` 与 `load(path)` 序列化和恢复单个 Builder 的完整静态蓝图文件，并由 `ProviderConfigBuilder`（接收 `ProviderSpec`）与 Factory 分别负责网关模型与产品模型发现。托管上下文由 `AgentContext.save(directory)` / `load(id, directory)` / `listContexts(directory)` 按显式目录路径持久化（常用路径为 `cfg.env.home / "contexts"`），不依赖活体 `Agent`。

待定事项包括上下文仓库跨 Agent 保存互斥、媒体回退的正文交付、基于本地 server SSE 的 token 级流式扩展和更多产品对标准 TurnContext 的无损映射。固定执行配置与运行态通过 EnvConfig 提供，字段与执行接口见 5.3。
