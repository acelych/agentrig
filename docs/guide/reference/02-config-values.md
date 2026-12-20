# 二、配置值与模型规格

本节涵盖构建后冻结下来的 8 个类：`AgentConfig`、`EnvConfig`、`HarnessConfig`、`CliToolConfig`、`ProviderConfig`、`ProviderSpec`、`ModelSpec`、`ApiFormat`，文末附 `JsonValue` 类型别名说明。

`AgentConfigBuilder.build()` 返回的 `AgentConfig` 是整个运行期唯一的**配置与运行时场地服务提供方**：它只承担“配置”这一职能，四个子配置（`EnvConfig`、`HarnessConfig`、`ProviderConfig`、`CliToolConfig`）在构建事务中把路径长度计算、客户端环境注入、沙箱白名单合并、专属缓存目录与工作区物化及静态兼容性校验一次性收口算清并冻结。`Agent`、`Harness`、`Execution`、`CliTool` 均单向消费这份对象提供的配置数据、场地资源和方法，各自不保存副本；构建期分配的独占环境目录也统一由它归口回收。

---

## 1. `AgentConfig`

**入口**：`from agentrig import AgentConfig`（定义于 `agentrig/utils/config.py`）

### 契约

- **构造方法**
  - `AgentConfig(*, harness: HarnessConfig, provider: ProviderConfig, env: EnvConfig, builder: AgentConfigBuilder, clits: CliToolConfig | None = None)`
    前四个关键字参数必填，`clits` 省略或为 `None` 时建立空 `CliToolConfig`；生产调用方始终经 `AgentConfigBuilder.build()` 构造，由 `build()` 独立克隆当前蓝图快照并传入 `builder`。不接受 `builder=None`，也不从运行态子配置反推静态蓝图。
- **公开字段**（均为普通公开字段，不加 `__setattr__` 拦截或 `@property` 备份槽）
  - `harness: HarnessConfig`：根据传入的产品名和选项重新构造，独立冻结选项树。
  - `provider: ProviderConfig`：用生效的不可变 `spec` 与 `model` 建立独立配置。
  - `env: EnvConfig`：运行期生效的目录、白名单与动态环境变量对象。
  - `builder: AgentConfigBuilder`：构建期克隆的内存蓝图快照，保留原始配置、所选供应商和 `clits` 声明。声明容器独立，业务参数按引用保留。可经 `AgentConfigBuilder(cfg.builder)` 派生新配置。
  - `clits: CliToolConfig`：保存冻结的 CLI 工具构建计划（工具声明快照、预定 Socket 目录路径、客户端环境增量与沙箱路径授权增量）；活工具实例与实际 Socket 服务仍由 `Agent` 创建并持有。
- **资源释放**
  - `close() -> None`：委托 `self.env.close()` 释放全部独占目录（`owned_paths` 与自动创建的临时工作区）并标记已关闭。如果某目录删除失败，未删项会留在列表中，支持再次调用 `close()` 重试。
  - `__enter__() -> AgentConfig` / `__exit__(...) -> bool`：支持独立 `with builder.build() as cfg:` 用法，进入时检查 `not self.env._closed`（已关闭则抛 `RuntimeError`），退出时调用 `close()`。

### 为什么这样设计

`AgentConfig` 作为专职的配置与场地服务提供方，把繁琐的运行时配置准备工作（工作区与专属 cache 物化、CLI 环境增量与沙箱路径综合、产品与供应商参数冻结）全部收口在 `Config` 体系内部，并直接携带一份独立的 `builder` 蓝图快照。这既保证配置与环境场地有唯一真相源和清理者、运行态子配置无需为反推蓝图重复存储静态字段，又让上层 `Agent` 在管理 `_harness`、`exe`、`_cli_tools` 三套活执行组件时保持纯粹轻量的调度 Facade，避免 `Config ↔ 活执行组件` 的双向循环引用。

### 用法

```python
from agentrig import Agent, AgentConfigBuilder

base = AgentConfigBuilder.default()

with Agent(base) as agent:
    selected = agent.cfg.provider.model
    print(selected.format() if selected is not None else "由后端选择模型")
    next_builder = AgentConfigBuilder(agent.cfg.builder).env.mode("sandbox")

with base.build() as cfg:
    assert cfg.harness.name == base.harness.name()
```

### 职责归属

- `AgentConfig` 聚合配置与资源声明；产品构造归 Factory，产品运行归 Harness，进程句柄归 Execution。
- 字段经所属子配置访问，例如选定模型通过 `cfg.provider.model` 读取。

---

## 2. `EnvConfig`

**入口**：`from agentrig.utils import EnvConfig`（通常经由 `agent.cfg.env` 访问，定义于 `agentrig/utils/config.py`）

### 契约

`EnvConfig` 只保存运行期真实生效的目录、白名单与动态环境变量；原始静态输入统一留在 `AgentConfig.builder.env` 中。

- **构造方法**
  - `EnvConfig(workspace=None, paths=(), env_vals=None, mode="host", *, owned_paths=(), home, home_contexts, home_cache)`
    `home`、`home_contexts`、`home_cache` 为必填关键字参数。`workspace` 为 `None` 时在 `__init__` 末尾直接创建临时目录（`agent-workspace-*`）并将 `owns_workspace` 置为 `True`。`owned_paths` 为 `tuple[Path, ...]`，其中每条路径必须唯一且在 `paths` 中标记为可写。
- **公开字段**
  - `home: Path`、`home_contexts: Path`、`home_cache: Path`：构建瞬间冻结的根目录路径。
  - `workspace: Path | None`：实际生效的工作区目录；`close()` 释放自有临时工作区后置为 `None`。
  - `owns_workspace: bool`：当前运行工作区是否归本对象所有并在关闭时删除。
  - `paths: tuple[tuple[Path, bool], ...]`：生效的沙箱原路径白名单（合并调用方、产品和工具客户端的授权）。
  - `owned_paths: tuple[Path, ...]`：由构建期预创建、退出时由本对象负责递归删除的产品专属缓存目录清单。
  - `mode: str`：`"host"` 或 `"sandbox"`。
- **动态环境变量与资源回收方法**
  - `getEnv() -> MappingProxyType[str, str]`：加锁返回当前运行期环境变量的只读拷贝。初始值在 `"host"` 模式下取 `os.environ` 副本叠加生效静态变量，在 `"sandbox"` 模式下从空字典起步叠加生效静态变量。
  - `setEnv(key: str, value: str) -> None`：校验并写入单个运行期环境变量。
  - `updateEnv(values: Mapping[str, str]) -> None`：校验并批量更新。
  - `unsetEnv(key: str) -> None`：校验键名后移除，不存在时忽略。
  - `close() -> None`：按逆序递归删除 `owned_paths` 和自有临时 `workspace`，全部完成后置 `_closed = True`。
  - `__del__() -> None`：GC 兜底回收残留临时目录并发出 `ResourceWarning`。

### 为什么这样设计

静态蓝图输入统一留在 `cfg.builder.env` 中，`EnvConfig` 维护生效的目录、白名单与带锁环境变量。`"sandbox"` 模式下环境从空字典起步，按显式配置注入所需变量。

### 用法

```python
workdir = agent.cfg.env.workspace
agent.cfg.env.setEnv("NO_COLOR", "1")
snapshot = agent.cfg.env.getEnv()
```

### 使用约定

- 静态输入通过 `cfg.builder.env` 读取，运行态通过 `cfg.env` 读取。
- `Execution` 根据环境配置构造沙箱命令并启动进程。
- 使用 `with` 或 `close()` 确定性回收资源；`__del__` 提供 GC 兜底和 `ResourceWarning`。

---

## 3. `HarnessConfig`

**入口**：`from agentrig.utils import HarnessConfig`（通常经由 `agent.cfg.harness` 访问，定义于 `agentrig/utils/config.py`）

### 契约

- **构造方法**：`HarnessConfig(name: str, options: Mapping[str, JsonValue] | None = None)`  
  校验 `name` 非空且首尾无空白；校验 `options` 为合法 JSON 对象（字符串键、有限浮点），并将其递归冻结为嵌套的 `MappingProxyType` 和 `tuple`。
- **公开字段**
  - `name: str`：产品名称。
  - `options: MappingProxyType[str, ...]`：深度冻结的只读选项树。

### 为什么这样设计

递归冻结之后，不管是顶层字典还是深层嵌套列表都无法在运行期被意外改写，保证整个运行过程中读取到的产品选项始终一致。

### 用法

```python
timeout = agent.cfg.harness.options.get("requestTimeout", 60)
```

### 职责归属

`HarnessConfig` 保存产品名称与选项值，Factory 校验选项语义，Harness 消费生效配置。

---

## 4. `CliToolConfig`

**入口**：`from agentrig.utils import CliToolConfig`（不从根包导出，通常经由 `agent.cfg.clits` 访问，定义于 `agentrig/utils/config.py`）

### 契约

与 `EnvConfig` 同构的显式运行配置类，承载 `CliToolConfigBuilder.build()` 产出的 CLI 工具装配计划及其独占的 Socket 目录资源。

- **公开字段**
  - `tools: Mapping[str, tuple[type[CliTool], tuple, dict]]`：冻结的工具装配声明快照，映射工具名到 `(工具类型, 位置参数, 关键字参数)`；无工具时为空映射。
  - `socket_dir: Path | None`：有工具声明时由 `CliToolConfigBuilder.build()` 独占创建的 `0700` Unix Socket 目录路径（位于 `HOME_CACHE / "clits" / <随机短名>`）；无工具或成功 `close()` 后为 `None`。
  - `env_vals: Mapping[str, str]`：冻结的客户端环境变量增量（含前置客户端目录的 `PATH`、`AGENTRIG_TOOL`、`AGENTRIG_TOOL_SOCKET_DIR`、`AGENTRIG_TOOL_PYTHON`、`AGENTRIG_TOOL_CLIENT`），在根构建事务内合入 `EnvConfig`；无工具时为空映射。
  - `paths: tuple[tuple[Path, bool], ...]`：`"sandbox"` 模式下所需的路径白名单授权增量（只读客户端／`/bin/sh`／Python 运行时依赖，以及可写的 `(socket_dir, True)`），在根构建事务内合入 `EnvConfig.paths`；`"host"` 模式或无工具时为 `()`。
- **公开方法**
  - `close() -> None`：若 `socket_dir` 非空，执行 `socket_dir.rmdir()` 回收空目录（`FileNotFoundError` 视为已回收；其他 `OSError` 如目录非空则保留 `socket_dir` 并重抛供下次重试），成功后清空 `socket_dir` 并置 `_closed = True`（幂等）。
  - `__del__() -> None`：析构兜底；若 `socket_dir` 仍未回收则尝试调用 `close()`，异常转为 `ResourceWarning`。

### 为什么这样设计

把“CLI 构建计划与 Socket 目录场地”收归 `CliToolConfig`（与 `EnvConfig` 同构）：一方面让根 `AgentConfigBuilder.build()` 能在交付 `AgentConfig` 的瞬间一次锁定生效环境变量和沙箱白名单（交付后 `Agent` 无需再篡改 `cfg.env`）；另一方面让 `Agent` 彻底脱离目录创建与 `rmdir` 清理逻辑，只专注活工具实例与按轮服务起停；同时 `socket_dir` 直接归口 `CliToolConfig`，运行期动态修改 `cfg.env` 环境变量也不会改变回收目标。

### 用法

```python
with Agent(builder) as agent:
    declared_names = list(agent.cfg.clits.tools)
    socket_dir = agent.cfg.clits.socket_dir
```

### 职责归属

`CliToolConfigBuilder.build()` 独占创建 `0700` Socket 目录并交由 `CliToolConfig` 持有；`CliToolConfig.close()`（经 `AgentConfig.close()` 委托）负责以 `rmdir` 回收空目录。活 `CliTool` 实例及按轮 IPC 服务起停由 `Agent` 管理。

---

## 5. `ProviderConfig`

**入口**：`from agentrig.utils import ProviderConfig`（通常经由 `agent.cfg.provider` 访问，定义于 `agentrig/utils/config.py`）

### 契约

- **构造方法**：`ProviderConfig(spec: ProviderSpec | None = None, model: ModelSpec | None = None)`  
  校验 `spec` 为 `ProviderSpec | None`、`model` 为 `ModelSpec | None`；若二者同时存在，要求 `model.provider == spec.name` 且 `model.api_format == spec.api_format`。
- **公开字段**
  - `spec: ProviderSpec | None`：当前生效的单个供应商凭据；OpenCode 使用本机原生配置时可为 `None`。
  - `model: ModelSpec | None`：当前选中的单个模型规格（含选定 `effort`）。
- **实例方法**
  - `__eq__(other) -> bool`：按 `(self.spec, self.model)` 比较值相等性。
- **静态方法**
  - `validateName(value: str) -> str`：要求非空、无空白字符与控制字符。
  - `validateGateway(value: str) -> str`：要求绝对 `http://` 或 `https://` URL 且带主机名，禁止内嵌用户名密码、查询串 `?`、片段 `#`、空白和控制字符，端口在 `1..65535` 之间。

### 为什么这样设计

一个活 `Agent` 在运行期不换模型，蓝图只保留一个可选外部供应商；运行态 `ProviderConfig` 只保留本次生效的单个 `spec` 与 `model`，把模型归属和供应商凭据统一收口在一处。

### 用法

```python
spec = agent.cfg.provider.spec
model = agent.cfg.provider.model
```

### 职责归属

供应商列表归全局库，网关发现归 `ProviderConfigBuilder`；`ProviderConfig` 保存本次生效的供应商和模型，具体 Harness 负责运行协议。

---

## 6. `ProviderSpec`

**入口**：`from agentrig import ProviderSpec`（定义于 `agentrig/utils/config.py`）

### 契约

不可变数据类（`@dataclass(frozen=True)`）。

- **字段**
  - `name: str`：供应商逻辑名称，须通过 `ProviderConfig.validateName`。
  - `api_format: ApiFormat`：接口协议格式，构造时自动用 `ApiFormat(...)` 规范化。
  - `gateway: str`：基础 HTTP/HTTPS 地址，须通过 `ProviderConfig.validateGateway`。
  - `api_key: str`：非空且不含控制字符的认证凭据；声明了 `field(repr=False)`，打印对象时不显示明文。
  - `models: tuple[ModelSpec, ...] = ()`：可选模型列表，传入列表自动冻结为元组。
  - `headers: Mapping[str, str] = MappingProxyType({})`：可选附加 HTTP 请求头（如企业/中转网关的 `x-api-vkey`、租户头等）；内部冻结为 `MappingProxyType` 并声明了 `field(repr=False)`，打印对象时不显示明文。
- **方法**
  - `toJson() -> dict[str, JsonValue]`：导出包含 `name`、`api_format`、`gateway`、`api_key`、`models`、`headers` 的自包含字典（与 `ModelSpec.toJson()` 对称）；HOME 配置和 Builder 蓝图中的 `provider_config` 都直接保存这种自包含对象的数组。
  - `fromJson(value: Mapping) -> ProviderSpec`（类方法）：严格校验字段并还原 `ProviderSpec`；`headers` 可省略，默认值为空映射。
- **构造校验**
  - `models` 内部无重名模型；每项的 `provider` 等于 `self.name`，`api_format` 等于 `self.api_format`。
  - `headers` 必须为 `Mapping[str, str]`；头名必须为非空 ASCII token（不含空白、冒号或控制字符），头值不得含控制字符（防头注入），不允许大小写重复键，且禁止覆盖 `Authorization`、`Content-Type`、`Host`、`Content-Length` 等保留头。

### 为什么这样设计

把 `api_key` 设为 `repr=False`，可以避免异常堆栈、日志或交互终端无意把密钥打印出来。在构造期强约束 `models` 与所属 `ProviderSpec` 的名称和协议一致，防止配置拼装时张冠李戴。

### 用法

```python
from agentrig import ApiFormat, ModelSpec, ProviderSpec

provider = ProviderSpec(
    name="deepseek",
    api_format=ApiFormat.OPENAI_COMPATIBLE,
    gateway="https://api.deepseek.com/v1",
    api_key="sk-secret",
    models=(
        ModelSpec(
            provider="deepseek",
            api_format=ApiFormat.OPENAI_COMPATIBLE,
            name="deepseek-reasoner",
            context_window=65536,
            max_tokens=8192,
        ),
    ),
)
```

### 使用约定

- 凭据由调用方显式提供。
- 调整模型清单时构造新的 `ProviderSpec`。

---

## 7. `ModelSpec`

**入口**：`from agentrig import ModelSpec`（定义于 `agentrig/utils/config.py`）

### 契约

不可变数据类（`@dataclass(frozen=True)`）。

- **字段**
  - `provider: str`：所属供应商名称。
  - `api_format: ApiFormat`：协议格式。
  - `name: str`：上游模型名，非空非纯空白。
  - `efforts: tuple[str, ...] = ()`：该模型支持的可选推理强度档位，元素非空且互不重复。
  - `effort: str | None = None`：当前选定档位；不为 `None` 时必须属于 `efforts`。
  - `context_window: int | None = None`：可选上下文窗口上限，正整数（拒绝 `bool`）。
  - `max_tokens: int | None = None`：可选输出上限，正整数（拒绝 `bool`）。
- **方法**
  - `selectEffort(effort: str | None) -> ModelSpec`：基于 `dataclasses.replace` 返回选定了新档位的副本，并重新触发校验。
  - `format() -> str`：格式化为 `"{provider}/{name}"`，有 `effort` 时为 `"{provider}/{name} ({effort})"`。
  - `toJson() -> dict[str, JsonValue]`：导出 7 个字段的标准字典。
  - `fromJson(value: Mapping) -> ModelSpec`（类方法）：严格要求恰好 7 个字段且 `efforts` 为列表。

### 为什么这样设计

把模型做成结构化值对象而不是 `"openai/gpt-5"` 这样的拼接字符串，既消除了字符串拆分歧义，也让推理强度（`efforts` 与 `effort`）成为显式契约：当某个产品不支持透传指定档位时，校验期就能明确拒绝，而不是悄悄忽略。

### 用法

```python
from agentrig import ApiFormat, ModelSpec

base_model = ModelSpec(
    provider="openai",
    api_format=ApiFormat.OPENAI,
    name="gpt-5",
    efforts=("low", "medium", "high"),
)
high_model = base_model.selectEffort("high")
assert high_model.format() == "openai/gpt-5 (high)"
```

### 职责归属

- 采样温度等产品专属参数通过 `HarnessConfig.options` 配置。
- `context_window` 描述模型容量，上层应用据此制定上下文组织与裁剪策略。

---

## 8. `ApiFormat`

**入口**：`from agentrig import ApiFormat`（定义于 `agentrig/utils/config.py`）

### 契约

字符串枚举（`str, Enum`），定义上游网关遵循的接口协议族：

- `ApiFormat.OPENAI = "openai"`：标准 OpenAI 协议。
- `ApiFormat.OPENAI_COMPATIBLE = "openai-compatible"`：OpenAI 兼容协议。

### 为什么这样设计

把协议格式与供应商名称分开后，你可以同时配置 `primary`、`staging`、`local-vllm` 三家不同名字的供应商而都使用 `OPENAI_COMPATIBLE`，不用靠猜测供应商名字来决定如何发请求。

### 用法

```python
from agentrig import ApiFormat

fmt = ApiFormat("openai-compatible")
assert fmt is ApiFormat.OPENAI_COMPATIBLE
```

### 职责归属

`ApiFormat` 表达协议族，供应商身份由 `ProviderSpec.name` 表达，产品扩展由相应 Harness 解释。

---

## 附：`JsonValue`

定义于 `agentrig/utils/misc.py` 的类型别名，供静态类型检查引用：

```python
JsonValue: TypeAlias = (
    str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
)
```

**入口**：`from agentrig import Json`。

- `Json.validate(value) -> None`：只校验，不修改输入。接受 `None`、布尔值、整数、有限浮点数、字符串，以及由这些值组成的列表和字符串键 `Mapping`。非字符串键、非有限数、循环引用或其他非法值抛出 `ValueError`。
- `Json.expectKeys(value, keys) -> None`：校验 `value` 为 `Mapping` 且顶层键集合恰好等于 `keys`，否则抛出 `ValueError`。
- `Json.copy(value) -> JsonValue`：按相同规则校验，递归创建独立的列表和普通字典，标量保持原值。只需判断合法性时使用 `validate`。
- `Json.loads(text, *, jsonc=False)` 解析完整文本，`Json.decode(text, index=0)` 解析前缀并返回结束游标；两者拒绝重复键和非有限数。
- `Json.readFile(path, *, jsonc=False)` 读取 UTF-8 普通文件，`Json.writeFile(path, value)` 以 `0600` 权限原子写入严格 JSON。

通用校验通过后，各对象仍负责自己的字段约束。例如数字是合法 JSON 值，但不能用作工具声明的 `parameters` 对象。
