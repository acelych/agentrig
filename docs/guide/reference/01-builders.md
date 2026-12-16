# 一、配置构建器

本节涵盖构建阶段的 5 个类：`AgentConfigBuilder`、`EnvConfigBuilder`、`ProviderConfigBuilder`、`HarnessConfigBuilder`、`CliToolConfigBuilder`。

在 AgentRig 里，**可修改的配置草稿**和**已生效的运行配置**分成两组类型。构建器记录声明，`build()` 创建拥有运行资源的 `AgentConfig`。工具声明可以引用应用提供的对象，构建器不管理这些对象的生命周期。

---

## 1. `AgentConfigBuilder`

**入口**：`from agentrig import AgentConfigBuilder`（定义于 `agentrig/utils/configbuilder.py`）

### 契约

`AgentConfigBuilder` 是所有运行配置的起点，聚合四个子构建器，负责蓝图读写与最终构建。

- **构造方法**
  - `AgentConfigBuilder(source: AgentConfigBuilder | AgentConfig | None = None)`  
    `source` 为 `None` 时创建空白蓝图，默认 `env.mode` 为 `"host"`。从 `AgentConfigBuilder` 或 `AgentConfig`（取 `source.builder`）派生时，复制静态配置和工具声明容器，保留工具类型和业务参数的引用。运行期临时工作区、动态环境变量修改和工具实例不参与派生。
- **公开字段**
  - `env: EnvConfigBuilder`：工作区、路径白名单、环境变量与隔离模式子构建器。
  - `harness: HarnessConfigBuilder`：执行产品与选项子构建器。
  - `provider: ProviderConfigBuilder`：上游供应商目录与选中模型子构建器。
  - `clits: CliToolConfigBuilder`：本进程内的工具类型与初始化参数，见[工具声明](#5-clitoolconfigbuilder)。
- **实例方法**
  - `validate() -> None`  
    执行静态与产品级校验：
    1. 检查 `harness.name` 非空、`harness.options` 为合法 JSON 对象，并通过 `harness.resolveFactory()` 在 `agentrig.harness.__all__` 中按 `Factory.name` 匹配唯一 `HarnessFactory`；
    2. 检查 `EnvConfigBuilder.HOME`、`HOME_CONTEXTS`、`HOME_CACHE` 保持父子路径关系；
    3. 检查 `env` 与 `provider` 的静态输入格式合法性；
    4. 调用匹配工厂的 `Factory.validate(self)` 校验供应商、模型兼容度、产品选项与运行环境。
  - `build() -> AgentConfig`  
    先调用 `validate()`。在 `"sandbox"` 模式下向 `Factory.getRequiredPaths(env_vals, home_cache)` 请求产品依赖路径，检查权限和所有权冲突，在 `home_cache` 下预创建全部 `owned=True` 的非符号链接独占目录，冻结当前 `HOME` 三个常量与生效运行态进 `EnvConfig`，解析选定 `ProviderConfig(spec, model)`，克隆当前蓝图快照挂入 `AgentConfig.builder`，最终返回 `AgentConfig`。中途任意一步失败时，已创建的独占目录会立即回滚删除。
  - `save(path: str | Path) -> None`  
    将静态蓝图原子写入指定 JSON 文件，文件权限 `0600`。内容只包含 `env`、`harness`、`provider_config`、`model` 四个顶层字段，不保存 `EnvConfigBuilder.HOME` 类常量和运行态目录。与 `writeHomeConfig()` 一样，保存不读取、校验或修改 `clits`。
  - `writeHomeConfig() -> None`
    将当前 Builder 的 provider 与默认 Harness／模型／选项原子写入 `EnvConfigBuilder.HOME / "config.json"`；配置脚本复用此入口，不自行拼装 HOME 配置。
- **类方法**
  - `readHomeConfig() -> AgentConfigBuilder`
    读取并校验 `EnvConfigBuilder.HOME / "config.json"`，先确定 Harness 并调用 `harness.default()`，再按顶层键应用 `default_options`，设置 `provider_config`，最后处理 `default_model`。`default_options` 省略、为 `{}` 或 `null` 时不覆盖；同名顶层键的值整体替换，不递归合并。省略 `default_model` 保留产品默认模型，显式 `null` 清空选中模型。
  - `default() -> AgentConfigBuilder`  
    无参数。委托 `readHomeConfig()` 完成产品默认导入和全局配置装配，不创建或回写全局文件。全局文件缺失或格式非法时直接报错；产品导入可按其契约发出告警，host 模式下可执行有界的原生 CLI 探测。
  - `getProviderList() -> list[ProviderSpec]`  
    无参数。只读取 `EnvConfigBuilder.HOME / "config.json"` 中的 `provider_config` 并返回 `ProviderSpec` 列表，不受全局 `default_*` 字段是否损坏的影响。
  - `load(path: str | Path) -> AgentConfigBuilder`  
    读取由 `save(path)` 生成的独立蓝图 JSON 文件并还原为新的 `AgentConfigBuilder`。与 `default()` 和 `readHomeConfig()` 一样，返回的 `clits` 为空。

### 为什么这样设计

把配置草稿与生效配置拆开，直接省掉了两类麻烦：

- **派生无副作用**：你可以从同一份 `base` 派生十份只改了 `workspace` 或 `model` 的蓝图，它们不会共享临时目录，修改其中一份也不会悄悄影响正在运行的 `Agent`。
- **全局默认配置与自定义路径界线清晰**：`default()` 和 `getProviderList()` 不收路径参数，统一以 `EnvConfigBuilder.HOME` 为准；要读独立文件就明确调 `load(path)`。调用方不需要猜“默认配置路径到底看参数还是看环境变量”。

### 用法

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder

base = AgentConfigBuilder.default()
review_builder = (
    AgentConfigBuilder(base)
    .env.workspace(Path("/srv/repo"))
    .env.mode("sandbox")
)
review_builder.save("/srv/configs/review.json")

with Agent(review_builder) as agent:
    ...
```

### 使用约定

- 蓝图保存 Harness 名称。`name(value)` 立即核对工厂是否唯一且已导出，构建时再次校验当前配置。
- `save()` 按原值保存 `api_key`，调用方负责凭据文件的访问权限与存放位置。
- 配置调整通过派生蓝图并构建新 Agent 生效。

---

## 2. `EnvConfigBuilder`

**入口**：`from agentrig import EnvConfigBuilder`（定义于 `agentrig/utils/configbuilder.py`）

### 契约

`EnvConfigBuilder` 同时承担进程级数据根目录定义与单个蓝图的环境配置。

- **类常量**
  - `HOME: Path`：全局数据根目录，初始值 `Path.home() / ".agents" / "agentrig"`。
  - `HOME_CONTEXTS: Path`：默认上下文目录，恒等于 `HOME / "contexts"`。
  - `HOME_CACHE: Path`：默认产品缓存根目录，恒等于 `HOME / "cache"`。
- **类方法**
  - `home(value: str | Path = _UNSET) -> Path`  
    不传参时返回当前 `HOME`。传入非空路径时原样保存为 `Path`（不做隐式 `~` 展开）并同步更新 `HOME`、`HOME_CONTEXTS` 和 `HOME_CACHE`，返回新的 `HOME`。如果只改其中一个常量破坏了三者关系，`validate()` 和 `build()` 会直接报错。
- **公开字段**
  - `root: AgentConfigBuilder`：所属根构建器。
- **实例方法**（不传参读取当前值，传参写入并返回 `root`）
  - `workspace(value: str | Path | None = _UNSET) -> Path | None | AgentConfigBuilder`  
    设置工作区路径。设为 `None` 表示由构建期自动创建临时工作区并在关闭时删除。
  - `paths(value: Sequence[tuple[str | Path, bool]] = _UNSET) -> tuple[tuple[Path, bool], ...] | AgentConfigBuilder`  
    设置额外可访问路径白名单，每项为 `(path, writable)`，其中 `writable` 必须是严格 `bool`。
  - `env_vals(value: Mapping[str, str] | None = _UNSET) -> dict[str, str] | AgentConfigBuilder`  
    设置显式注入的静态环境变量。键名不可为空或包含 `=`、`\0`，值不可包含 `\0`。读取时返回新字典副本。
  - `mode(value: str = _UNSET) -> str | AgentConfigBuilder`  
    设置隔离模式，仅接受 `"host"` 或 `"sandbox"`。

### 为什么这样设计

把 `HOME`、`HOME_CONTEXTS`、`HOME_CACHE` 放在 `EnvConfigBuilder` 类层级，而不是写进单份蓝图 JSON，有两个直接好处：

1. 同一份蓝图文件复制到另一台机器或 CI 环境时，不会带着开发机的 `/home/alice/.agents/agentrig` 路径。
2. 进程内切换 `EnvConfigBuilder.home(...)` 去构造新 `Agent` 时，之前已经构建好的 `AgentConfig` 已经把当时的目录快照冻结在内部，互不干扰。

### 用法

```python
from pathlib import Path
from agentrig import AgentConfigBuilder, EnvConfigBuilder

EnvConfigBuilder.home(Path("/tmp/agentrig-staging"))

builder = (
    AgentConfigBuilder.default()
    .env.workspace(Path("/srv/project"))
    .env.paths([(Path("/srv/datasets"), False), (Path("/srv/output"), True)])
    .env.env_vals({"PYTHONUNBUFFERED": "1"})
    .env.mode("sandbox")
)
```

### 使用约定

- 沙箱按原路径白名单授权；访问 `HOME`、`HOME_CONTEXTS` 中的材料需要显式声明路径。
- 环境变量写入蓝图自身的 `env_vals`，目录资源在 `build()` 时创建。

---

## 3. `ProviderConfigBuilder`

**入口**：`from agentrig import ProviderConfigBuilder`（定义于 `agentrig/utils/configbuilder.py`）

### 契约

`ProviderConfigBuilder` 管理蓝图中的上游供应商目录与选中模型，并提供两个不依赖 `Agent` 实例的静态探测方法。

- **公开字段**
  - `root: AgentConfigBuilder`：所属根构建器。
- **实例方法**
  - `providers(value: Mapping[str, ProviderSpec] | Sequence[ProviderSpec] = _UNSET) -> dict[str, ProviderSpec] | AgentConfigBuilder`
    不传参时返回 `{name: ProviderSpec}` 字典副本；传参时校验名称与重复性后整体替换，返回 `root`（传空字典 `{}` 或空序列 `[]` 清空，传 `None` 抛出 `ValueError`）。
  - `model(value: ModelSpec | None = _UNSET) -> ModelSpec | None | AgentConfigBuilder`  
    不传参时返回当前 `ModelSpec | None`；传参时校验类型并写入，返回 `root`。
- **静态方法**
  - `getProvidedModelList(spec: ProviderSpec, try_efforts: bool = False) -> tuple[ModelSpec, ...]`  
    向 `spec.gateway` 发起有界 HTTP `GET /models` 请求，返回规范化后的 `tuple[ModelSpec, ...]`。默认 `try_efforts=False` 只填 `(provider, api_format, name)`。传入 `try_efforts=True` 时，为每个模型额外发送一次带无效推理档位的请求。若网关在 `400`/`422` 响应中列出支持值，则解析填入 `efforts`，否则保持 `efforts=()`。网关可能忽略该参数，是否推理和计费由网关决定。该方法不修改构建器。
  - `verified(spec: ProviderSpec, model: ModelSpec | None = None) -> bool`  
    探测 `spec` 对应的网关与凭据是否可达；传入 `model` 时一并确认该模型存在于远端 `/models` 列表（仅核对身份，不验证推理能力）。目标网关可达但指定模型不存在时返回 `False`；参数非法、网络故障、鉴权失败或返回非法 JSON 时抛出对应异常（`TypeError` / `ValueError` / `RuntimeError`）。

### 为什么这样设计

调用方往往在挑选模型阶段就需要拉列表和测连通，此时还没有工作区，也没有必要先创建一个 `Agent`。把这两个操作做成接收纯值 `ProviderSpec` 的静态方法，既不散落成无归属的模块函数，也不偷偷改写构建器状态。

### 用法

```python
from agentrig import AgentConfigBuilder, ApiFormat, ProviderConfigBuilder, ProviderSpec

spec = ProviderSpec(
    name="primary",
    api_format=ApiFormat.OPENAI_COMPATIBLE,
    gateway="https://api.example.com/v1",
    api_key="sk-...",
)
models = ProviderConfigBuilder.getProvidedModelList(spec)
if models and ProviderConfigBuilder.verified(spec, models[0]):
    builder = (
        AgentConfigBuilder()
        .provider.providers([spec])
        .provider.model(models[0])
        .harness.name("native")
    )
```

### 使用约定

- 远端模型查询由调用方在构建前显式发起，查询结果描述当次请求观察到的能力。
- 调用方按查询结果构造 `ProviderSpec` 和 `ModelSpec`，再写入蓝图供 `build()` 消费。

---

## 4. `HarnessConfigBuilder`

**入口**：通过 `builder.harness` 访问（定义于 `agentrig/utils/configbuilder.py`，未单独导出于 `agentrig.__all__`）

### 契约

`HarnessConfigBuilder` 负责选择执行产品、写入产品专属 JSON 选项，以及从本机产品导入默认配置。

- **公开字段**
  - `root: AgentConfigBuilder`：所属根构建器。
- **实例方法**
  - `name(value: str | type[HarnessFactory] = _UNSET, *, default: bool = False) -> str | AgentConfigBuilder`
    无参返回当前名称，初始值为 `"native"`。传入名称或工厂类时立即解析唯一导出的工厂；未知、重名、未导出或 `None` 均报错，原配置不变。仅切换名称时清除旧选项。普通选择补齐非交互选项，`default=True` 还导入本机配置。
  - `options(value: Mapping[str, JsonValue] = _UNSET) -> dict[str, JsonValue] | AgentConfigBuilder`
    不传参时返回有效选项的深拷贝。传入映射时按顶层键更新，同名值整体替换。只传 `{"agent": "review"}` 会保留已有权限；传 `{"permissions": {"read": "allow"}}` 会替换整张权限表。`{}` 不改变配置。要撤销 OpenCode 的工具权限，显式传 `{"permissions": "deny"}`。
  - `default(target: str | type[HarnessFactory] | None = None) -> AgentConfigBuilder`  
    省略 `target` 时沿用当前名称，调用 `name(..., default=True)`，成功后返回 `root`。工厂应先读完并校验，Builder 不会替第三方工厂撤销已经写入的配置。
  - `resolveFactory(target: str | type[HarnessFactory] | None = None) -> type[HarnessFactory]`  
    按产品名或工厂类（省略时取当前 `harness.name()`）从 `agentrig.harness.__all__` 精确解析唯一导出的具体 `HarnessFactory` 子类；缺失、重名或未导出时直接报错。

### 为什么这样设计

- **换产品清空旧选项**：从 `"native"` 换到 `"opencode"` 时，如果旧的 `allowedTools` 留在 `options` 里，只会制造莫名其妙的校验错误。名称变化即清零 `options`，在配置期把串味挡住。
- **工厂负责配置自己的选项**：工厂直接接收原 Builder，不需要复制工作区、环境和 CLI 工具声明。

### 用法

```python
from pathlib import Path
from agentrig import AgentConfigBuilder
from agentrig.harness import OpenCodeHarnessFactory

builder = (
    AgentConfigBuilder()
    .env.workspace(Path("/srv/repo"))
    .env.mode("sandbox")
    .harness.default(OpenCodeHarnessFactory)
    .harness.options({"promptMode": "append", "permissions": {"bash": "allow"}})
)
```

### 使用约定

- 工厂发现以 `agentrig.harness.__all__` 的显式导出和产品名称精确匹配为准。
- `options()` 校验 JSON 结构，`AgentConfigBuilder.validate()` 委托产品校验选项语义。
- `harness.default()` 的写入范围为产品名称、选项、供应商与模型；环境配置和已登记的 CLI 工具保持调用方声明的值。

---

## 5. `CliToolConfigBuilder`

**入口**：`builder.clits`（定义于 `agentrig/utils/configbuilder.py`）。与根 Builder 一起创建，初始声明表为空。

### 契约

- `root: AgentConfigBuilder`：所属根构建器。所有编辑方法都返回 `root`，便于连续调用 `.clits.add(...)`。
- `add(tool_type: type[CliTool], *args, **kwargs) -> AgentConfigBuilder`：按 `tool_type.name` 登记一个具体工具类和传给 `hookInit` 的业务参数。实例、抽象类和非 `CliTool` 类型抛 `TypeError`，重名抛 `ValueError`。登记时不构造工具、不执行钩子。
- `remove(name: str) -> AgentConfigBuilder`：按工具名删除声明。名称不存在时抛 `KeyError`。
- `clear() -> AgentConfigBuilder`：清空本蓝图中的工具声明。
- `tools() -> Mapping[str, tuple[type[CliTool], tuple, dict]]`：按登记顺序返回名称到 `(工具类型, 位置参数, 关键字参数)` 的映射。返回的声明容器与内部 `_tools` 隔离，业务对象仍按引用传递。

### 复制与持久化

以下示例沿用 [FindingTool](../06-clitool.md)。`inbox` 是应用持有的队列，`project` 是普通字符串，两者遵循相同的内存装配规则。

```python
from queue import Queue
from agentrig import AgentConfigBuilder

inbox = Queue()
base = AgentConfigBuilder.default().clits.add(FindingTool, inbox, project="AgentRig")
derived = AgentConfigBuilder(base)
derived.clits.clear()             # 不影响 base
base.save("review.json")          # 不处理工具类、队列或 project
loaded = AgentConfigBuilder.load("review.json")
loaded.clits.add(FindingTool, inbox, project="AgentRig")
```

内存复制包括 `cfg.builder` 快照：每份蓝图独立管理名称和参数容器，位置参数中的元素与关键字参数的值仍指向原对象。`build()` 只生成配置，`Agent(builder)` 才将同一份 `cfg` 和声明中的参数传给各工具类型。`clits` 没有独立的 `build()`，也没有工具类型发现或导入步骤。
