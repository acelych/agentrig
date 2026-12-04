# 二、配置值与模型规格

本节涵盖构建后冻结下来的 7 个类：`AgentConfig`、`EnvConfig`、`HarnessConfig`、`ProviderConfig`、`ProviderSpec`、`ModelSpec`、`ApiFormat`，文末附 `JsonValue` 类型别名说明。

`AgentConfigBuilder.build()` 返回的 `AgentConfig` 是整个运行期的唯一真相源：`Agent`、`Harness`、`Execution` 都从这份对象读取配置，各自不保存副本；构建期分配的独占目录也统一由它归口回收。

---

## 1. `AgentConfig`

**入口**：`from agentrig import AgentConfig`（定义于 `agentrig/utils/config.py`）

### 契约

- **构造与拷贝限制**
  - 禁止直接实例化：`AgentConfig(...)` 直接抛出 `TypeError("Use AgentConfigBuilder")`，必须由 `AgentConfigBuilder.build()` 生成。
  - 禁止拷贝：`copy.copy(cfg)` 与 `copy.deepcopy(cfg)` 均抛出 `TypeError`。需要派生新配置时调用 `toBuilder()`。
- **只读属性与读取方法**
  - `harness -> HarnessConfig`：冻结的产品名与只读选项树。
  - `provider_config -> ProviderConfig`：冻结的供应商目录。
  - `env -> EnvConfig`：冻结的环境蓝图与运行期资源状态。
  - `model() -> ModelSpec | None`：当前选定的模型规格，与 `AgentConfigBuilder.model()` 保持同名。
- **派生与资源释放**
  - `toBuilder() -> AgentConfigBuilder`：从静态蓝图字段还原一份新的 `AgentConfigBuilder`，不包含运行期临时工作区和动态环境变量改动。
  - `close() -> None`：释放 `env` 拥有的全部独占目录（`owned_paths` 与自动创建的临时工作区）并标记已关闭。如果某目录删除失败，未删项会留在列表中，支持再次调用 `close()` 重试。
  - `__enter__() -> AgentConfig` / `__exit__(...) -> bool`：支持独立 `with builder.build() as cfg:` 用法，进入时确保 `runtime_workspace` 就绪，退出时调用 `close()`。

### 为什么这样设计

如果把临时工作区和产品缓存目录交给别的模块去管，一旦调用方单独调用 `builder.build()` 做预检，这些目录就成了没人清理的孤儿。把静态配置和因这份配置创建的目录绑定在同一个 `AgentConfig` 上，并且禁止拷贝，就保证了一份独占资源永远只有一个所有者。

### 用法

```python
from agentrig import Agent, AgentConfigBuilder

base = AgentConfigBuilder.default()

with Agent(base) as agent:
    print(agent.cfg.model().format())
    next_builder = agent.cfg.toBuilder().env.mode("sandbox")

with base.build() as cfg:
    assert cfg.harness.name == "native"
```

### 明确不做什么

- 不持有 `HarnessFactory`、`Harness` 或任何子进程句柄。
- 不支持原地修改已冻结的蓝图字段。

---

## 2. `EnvConfig`

**入口**：`from agentrig.utils import EnvConfig`（通常经由 `agent.cfg.env` 访问，定义于 `agentrig/utils/config.py`）

### 契约

`EnvConfig` 将“用户当初填的蓝图”和“运行期实际生效的目录与环境变量”拆开存放。

- **类常量**
  - `MODES: frozenset[str] = frozenset({"host", "sandbox"})`
- **构造方法**
  - `EnvConfig(workspace=None, paths=(), env_vals=None, mode="host", *, runtime_paths=None, owned_paths=(), home, home_contexts, home_cache)`  
    `home`、`home_contexts`、`home_cache` 为必填关键字参数，严格校验 `home_contexts == home / "contexts"` 与 `home_cache == home / "cache"`。`owned_paths` 中每条路径必须唯一且在 `runtime_paths` 中标记为可写。
- **冻结蓝图属性**
  - `home -> Path`、`home_contexts -> Path`、`home_cache -> Path`：构建瞬间冻结的根目录路径。
  - `workspace -> Path | None`：用户显式指定的工作区；未指定时为 `None`。
  - `paths -> tuple[tuple[Path, bool], ...]`：用户声明的额外白名单路径。
  - `env_vals -> MappingProxyType[str, str]`：用户声明的静态环境变量。
  - `mode -> str`：`"host"` 或 `"sandbox"`。
- **运行态属性**
  - `runtime_workspace -> Path`：实际生效的工作区目录。若 `workspace` 不为 `None` 则直接返回它；否则在首次访问时创建临时目录（`agent-workspace-*`）并将 `owns_workspace` 置为 `True`。注意 `AgentConfigBuilder.build()` 在返回前会主动访问一次该属性以完成物化。已关闭时访问抛出 `RuntimeError`。
  - `owns_workspace -> bool`：当前运行工作区是否归本对象所有并在关闭时删除。
  - `runtime_paths -> tuple[tuple[Path, bool], ...]`：用户 `paths` 与沙箱产品 `RequiredPath` 合并后的最终路径白名单。
  - `owned_paths -> tuple[Path, ...]`：由构建期预创建、退出时由本对象负责删除的独占目录清单。
- **线程安全的动态环境变量方法**
  - `runtime_env_vals() -> MappingProxyType[str, str]`：返回当前运行期环境变量的只读拷贝。初始值在 `"host"` 模式下取 `os.environ` 副本叠加 `env_vals`，在 `"sandbox"` 模式下从空字典起步叠加 `env_vals`。
  - `setEnv(key: str, value: str) -> None`：校验并写入单个运行期环境变量。
  - `updateEnv(values: Mapping[str, str]) -> None`：校验并批量更新。
  - `unsetEnv(key: str) -> None`：校验键名后移除，不存在时忽略。

### 为什么这样设计

把 `workspace` 与 `runtime_workspace`、`paths` 与 `runtime_paths`、`env_vals` 与 `runtime_env_vals()` 一一分开，解决了一个很实际的问题：运行期需要临时目录、系统动态库挂载和临时环境变量，但用户调用 `toBuilder()` 派生下一份蓝图时，不应该把这些运行期杂质带回蓝图里。同时，`"sandbox"` 模式下动态环境从空字典起步，从源头杜绝宿主机密钥泄漏。

### 用法

```python
workdir = agent.cfg.env.runtime_workspace
agent.cfg.env.setEnv("NO_COLOR", "1")
snapshot = agent.cfg.env.runtime_env_vals()
```

### 明确不做什么

- 不提供修改静态蓝图 `env_vals` 的方法。
- 不直接构造 `bwrap` 命令或启动进程，这些归 `Execution`。
- 虽然带有 `__del__` 兜底回收并报 `ResourceWarning`，但不应依赖 GC，始终应使用 `with` 或 `close()`。

---

## 3. `HarnessConfig`

**入口**：`from agentrig.utils import HarnessConfig`（通常经由 `agent.cfg.harness` 访问，定义于 `agentrig/utils/config.py`）

### 契约

- **构造方法**：`HarnessConfig(name: str, options: Mapping[str, JsonValue] | None = None)`  
  校验 `name` 非空且首尾无空白；校验 `options` 为合法 JSON 对象（字符串键、有限浮点），并将其递归冻结为嵌套的 `MappingProxyType` 和 `tuple`。
- **只读属性**
  - `name -> str`：产品名称。
  - `options -> MappingProxyType[str, ...]`：深度冻结的只读选项树。

### 为什么这样设计

递归冻结之后，不管是顶层字典还是深层嵌套列表都无法在运行期被意外改写，保证整个运行过程中读取到的产品选项始终一致。

### 用法

```python
timeout = agent.cfg.harness.options.get("requestTimeout", 60)
```

### 明确不做什么

- 不保存 `HarnessFactory` 或 `Harness` 实例，也不解释具体产品的选项含义。

---

## 4. `ProviderConfig`

**入口**：`from agentrig.utils import ProviderConfig`（通常经由 `agent.cfg.provider_config` 访问，定义于 `agentrig/utils/config.py`）

### 契约

- **构造方法**：`ProviderConfig(providers: Mapping[str, ProviderSpec] | Sequence[ProviderSpec] | None = None)`  
  接受映射或序列，校验名称合法、无重名且映射键与 `spec.name` 一致，内部封装为 `MappingProxyType`。
- **只读属性**：`providers -> MappingProxyType[str, ProviderSpec]`。
- **实例方法**
  - `get(name: str) -> ProviderSpec | None`：查找供应商，未找到返回 `None`。
  - `require(name: str) -> ProviderSpec`：查找供应商，未找到抛出 `KeyError`。
  - `names() -> tuple[str, ...]`：按声明顺序返回所有供应商名称。
  - `__eq__(other) -> bool`：按值比较相等性。
- **静态方法**
  - `validateName(value: str) -> str`：要求非空、无空白字符与控制字符。
  - `validateGateway(value: str) -> str`：要求绝对 `http://` 或 `https://` URL 且带主机名，禁止内嵌用户名密码、查询串 `?`、片段 `#`、空白和控制字符，端口在 `1..65535` 之间。

### 为什么这样设计

把名称和网关的校验集中在 `ProviderConfig` 静态方法上，供 `ProviderSpec`、`ModelSpec` 和构建器共用，保证无论配置从 JSON 加载还是代码构造，都经过完全同一套边界检查。

### 用法

```python
provider = agent.cfg.provider_config.require(agent.cfg.model().provider)
gateway = provider.gateway
```

### 明确不做什么

- 不发起网络请求，不拼接具体 API 路径，也不记录当前选中了哪一家供应商。

---

## 5. `ProviderSpec`

**入口**：`from agentrig import ProviderSpec`（定义于 `agentrig/utils/config.py`）

### 契约

不可变数据类（`@dataclass(frozen=True)`）。

- **字段**
  - `name: str`：供应商逻辑名称，须通过 `ProviderConfig.validateName`。
  - `api_format: ApiFormat`：接口协议格式，构造时自动用 `ApiFormat(...)` 规范化。
  - `gateway: str`：基础 HTTP/HTTPS 地址，须通过 `ProviderConfig.validateGateway`。
  - `api_key: str`：非空且不含控制字符的认证凭据；声明了 `field(repr=False)`，打印对象时不显示明文。
  - `models: tuple[ModelSpec, ...] = ()`：可选模型列表，传入列表自动冻结为元组。
- **构造校验**
  - `models` 内部无重名模型；每项的 `provider` 等于 `self.name`，`api_format` 等于 `self.api_format`。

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

### 明确不做什么

- 不自动读取 `OPENAI_API_KEY` 等宿主机环境变量，凭据必须显式提供。
- 不提供原地修改模型清单的方法。

---

## 6. `ModelSpec`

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

### 明确不做什么

- 不承载采样温度等产品私有超参，那些属于 `HarnessConfig.options`。
- 不根据 `context_window` 自动裁剪历史对话。

---

## 7. `ApiFormat`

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

### 明确不做什么

- 不用来表示具体厂商名称，也不描述厂商私有扩展字段。

---

## 附：`JsonValue`

定义于 `agentrig/utils/values.py` 的类型别名，供静态类型检查引用：

```python
JsonValue: TypeAlias = (
    str | int | float | bool | None | list["JsonValue"] | dict[str, "JsonValue"]
)
```

运行期的严格 JSON 检查（禁止 `NaN`/`Infinity`、要求字符串字典键）由各所属对象分别落实，包括 `HarnessConfig._checkJson`、`CustomToolCall.validateJsonValue` 与 `NativeSerializer.parseStrictJson`。
