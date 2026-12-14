# 01. 配置与模型发现

> 完整签名与校验规则见手册：[01. 配置构建器](reference/01-builders.md) 与 [02. 配置值与模型规格](reference/02-config-values.md)。

写 Agent 程序时，配置很容易变成一团乱麻：环境变量里写了一个密钥，本地配置文件里写了一个默认模型，代码里又改了一半参数。等到线上出问题，往往连“这一次到底连向哪个网关”都要翻半天日志。

`AgentConfigBuilder` 提供四个入口：`env`、`provider`、`harness` 配置可保存的值，`clits` 登记本进程内使用的 CLI 工具。普通配置项后写覆盖先写；工具按名称登记，重名时报错。

## 同一个方法，读写两用

Builder 的配置项有个小默契：**空手来，就看看当前值；带着值来，就把配置改好。** 例如，`mode()` 是读取，`mode("sandbox")` 是设置：

```python
from agentrig import AgentConfigBuilder

builder = AgentConfigBuilder()
current_mode = builder.env.mode()   # 读：默认是 "host"
builder.env.mode("sandbox")         # 写：设为 "sandbox"
current_mode = builder.env.mode()   # 再读：得到 "sandbox"
```

这套读写方式适用于下列三个子 Builder 的配置项：

| 子 Builder | 配置项 |
| --- | --- |
| `env` | `workspace`、`paths`、`env_vals`、`mode` |
| `provider` | `providers`、`model` |
| `harness` | `name`、`options` |

设置完成后，方法会把你“送回”根 `builder`，方便接着配置另一部分。因此，连续设置环境时，每一步都从 `.env` 出发；想换到产品配置，接上 `.harness` 就行：

```python
builder = (
    AgentConfigBuilder()
    .env.workspace("./repo")
    .env.mode("sandbox")
    .harness.name("native")
)

workspace = builder.env.workspace()  # 读取时拿到的是路径值
```

第四个入口 `builder.clits` 管理一组工具声明。用 `builder.clits.add(FindingTool, inbox, project="AgentRig")` 登记工具类型和业务参数，`builder.clits.tools()` 查看声明。`add()` 也返回根 Builder。完整示例见[自定义 CLI 工具](06-clitool.md)。

记住返回值就容易读懂这种链式写法：**读取拿到值，设置拿回根 Builder。** 同理，连续配置供应商与模型写作 `builder.provider.providers([spec]).provider.model(model)`，中间的第二个 `.provider` 正是在重新进入供应商配置。

还有一个容易看漏的小区别：**空括号是“看看”，`None` 是一个明确传入的值。** 对允许清空的配置项，它表示重置选择：

```python
selected_model = builder.provider.model()  # 看看选了哪个模型
builder.provider.model(None)              # 清除模型选择

builder.env.workspace(None)               # 构建时自动分配临时工作区
```

`None` 的含义由配置项决定，例如 `mode` 只接受 `"host"` 或 `"sandbox"`。另有一个类级入口 `EnvConfigBuilder.home()`：它也支持无参读、有参写，但管理的是进程级目录基线，返回 `Path`。`build()`、`save()`、`default()` 等动作方法则按各自的用途调用，下面逐一介绍。

---

## 四种准备配置的方法

为了得到一份可以传给 `Agent(builder)` 的配置，有四种常用路径，分别对应不同的使用场景。

| 做法 | 入口 | 数据来源 | 适用场景 |
| --- | --- | --- | --- |
| 读取全局默认配置 | `AgentConfigBuilder.default()` | `~/.agents/agentrig/config.json` | 个人开发机，已经配好默认产品和模型 |
| 只读供应商并在线查模型 | `AgentConfigBuilder.getProviderList()` + `ProviderConfigBuilder` | 全局供应商列表 + 远端 `/models` 接口 | 服务端或多角色脚本，不想受全局默认模型影响 |
| 导入本机产品默认配置 | `builder.harness.default(target)` | 本机已安装产品的配置，如 `opencode.json` | 想直接沿用本机调好的 OpenCode 配置或 Native 默认选项 |
| 读写独立蓝图文件 | `builder.save(path)` / `AgentConfigBuilder.load(path)` | 任意指定路径的 JSON 文件 | 团队共享预设，按角色保存固定配置 |

### 方法一：读取全局默认配置

如果你已经用仓库里的 `./scripts/config.py` 配好了本机全局配置，直接调用 `AgentConfigBuilder.default()` 是最快的方式：

```python
from agentrig import Agent, AgentConfigBuilder, AgentContext

with Agent(AgentConfigBuilder.default()) as agent:
    result = agent.run(AgentContext(), "梳理当前工作区的入口模块")
    print(result.status.name, len(result.turns))
```

`default()` 先根据全局文件的 `default_harness` 确定产品，自动调用 `harness.default()`；接着按顶层键应用 `default_options`，设置供应商列表 `provider_config`，最后处理 `default_model`。省略 `default_harness` 或写为 `null` 时选择 `native`。`default_options` 省略、为 `{}` 或 `null` 时保留产品选项；非空时只覆盖同名顶层键，例如保存的 `permissions` 会整体替换导入的 `permissions`。直接调用 `builder.harness.options({})` 则会清空当前选项。省略 `default_model` 会保留导入的模型，显式 `null` 会清空选中模型。

加载之后，可以继续在内存里覆盖任意字段，原文件不会被改动：

```python
builder = (
    AgentConfigBuilder.default()
    .harness.name("native")
    .env.mode("sandbox")
    .env.workspace("./repo")
)
```

### 方法二：只取供应商，动态探测远端模型

在后台服务或批处理脚本里，通常不希望机器上的全局默认模型偷偷渗进业务任务。这时可以用 `AgentConfigBuilder.getProviderList()`。

它只读取全局配置里的供应商列表，返回 `list[ProviderSpec]`；哪怕全局文件里的默认模型已经失效，也不会影响读取。拿到 `ProviderSpec` 后，可以直接测试连通性并拉取远端模型目录：

```python
from agentrig import AgentConfigBuilder, ProviderConfigBuilder

providers = {spec.name: spec for spec in AgentConfigBuilder.getProviderList()}
spec = providers["corp-gateway"]

if not ProviderConfigBuilder.verified(spec):
    raise RuntimeError("供应商网关不可达")

remote_models = ProviderConfigBuilder.getProvidedModelList(spec, try_efforts=True)
selected = remote_models[0]

# 如果本地为该供应商登记了带推理强度档位的模型，或探测到了 efforts，可以选定具体档位再核对
if spec.models:
    candidate = spec.models[0].selectEffort("high")
    if ProviderConfigBuilder.verified(spec, candidate):
        selected = candidate

builder = (
    AgentConfigBuilder()
    .provider.providers([spec])
    .provider.model(selected)
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"], "requestTimeout": 60})
)
```

上面这段代码里，有两处细节值得顺着看下去。

第一处是 `try_efforts=True`。标准 OpenAI 的 `/models` 接口只返回模型名称，并不附带推理强度档位和上下文窗口；因此 `getProvidedModelList(spec)` 默认只发一次 `GET /models`，返回的 `ModelSpec` 只有 `(provider, api_format, name)`。如果你希望顺手拿到每个模型支持的推理档位，可以把 `try_efforts=True` 打开：库会对列出的模型额外发一次带非法值的请求，网关在参数校验层就会返回 `400` 或 `422`，不会进入模型推理，也不产生推理费用。只要报错里列出了合法值，库就会解析并填入 `efforts`；遇到不返回枚举或直接忽略参数的网关，则保持空元组，不会让查询失败。

第二处是方法名本身。稍后阅读接口时，你会发现 `OpenCodeHarnessFactory` 上也有一个同名方法 `OpenCodeHarnessFactory.getProvidedModelList()`，而且不收任何参数。两者同名，是因为它们都返回 `tuple[ModelSpec, ...]`，但询问的对象不同：`ProviderConfigBuilder.getProvidedModelList(spec)` 问的是**你指定的 HTTP 网关**，而 `HarnessFactory.getProvidedModelList()` 问的是**这个执行产品自己在本机维护了哪些模型**。`NativeHarnessFactory` 不自带模型库，返回空元组 `()`；`OpenCodeHarnessFactory` 则读取本机 OpenCode 的模型目录（含内置能力表与 `opencode.json` 中的声明），因此可以直接带出 `efforts`、`context_window` 与 `max_tokens`。

### 方法三：导入本机产品的默认配置

开始之前，先分清 `harness.name(...)` 与 `harness.default(...)` 的区别。`harness.name(...)` 只决定最后启动哪一个 Harness，以及这份配置由哪一家工厂校验；空白构建器的初始值是 `"native"`，它不会替你填写任何默认配置。`harness.default(...)` 则多走一步：在指定目标 Harness 的同时，还会按该产品的规则把默认选项、模型与供应商一并载入。

如果你本机安装了 OpenCode 并且已经调好了配置，可以直接调用 `builder.harness.default(...)`，传入产品名字符串或对应的工厂类。若省略参数，它会沿用构建器当前的 `harness.name()`，空白构建器下即落到 `"native"`：

```python
from agentrig import AgentConfigBuilder
from agentrig.harness import OpenCodeHarnessFactory

# 沿用本机 OpenCode 的全部默认配置
local_oc = (
    AgentConfigBuilder()
    .env.workspace("./repo")
    .harness.default(OpenCodeHarnessFactory)
)

# 复用本机 OpenCode 的选项，但改用自己的供应商和模型
custom_oc = (
    AgentConfigBuilder()
    .env.workspace("./repo")
    .harness.default("opencode")
    .provider.providers([spec])
    .provider.model(selected)
)
```

注意第二段代码里的书写顺序：`.provider.providers(...).provider.model(...)` 必须放在 `.harness.default("opencode")` 之后。因为导入本机 OpenCode 默认配置时，为了避免残留旧的自定义网关，它会先清空 `provider` 再写入本机解析出的选项与模型。AgentRig 不等待人类审批，因此 OpenCode 默认导入会将所有 `"ask"` 转为 `"allow"`，保留显式 `"deny"`，并禁用 `question` 工具；本机没有权限声明时采用允许默认值。`AgentConfigBuilder.default()` 自动完成产品导入后，再应用 AgentRig 保存的供应商和模型。

`harness.default(...)` 在临时副本上执行；如果导入抛出错误，或产品代码试图改写 `env`，原 `builder` 保持不变。OpenCode 导入只静态读取本机全局及显式指定的 JSON／JSONC 文件；host 模式下匹配默认模型时可能启动原生 CLI。无效权限会告警并回退为拒绝，默认模型无法匹配时会告警并保持未选中。

### 方法四：保存和加载独立的预设文件

全局配置文件 `~/.agents/agentrig/config.json` 之所以只存供应商列表、默认 Harness、默认模型和默认 Harness 选项（`default_options`），是因为这四项属于跨任务共用的模型与后端基线，统一维护后就能让下游任务拿到就跑；而 `workspace`、`paths`、`env_vals` 和 `mode` 随具体任务变化，放在全局文件里反而容易互相干扰，因此刻意不写入其中。

如果你需要把某个具体角色（比如只读代码审查员）的环境、产品和模型配置存下来反复使用，可以用 `save(path)` 和 `load(path)`：

```python
from pathlib import Path
from agentrig import AgentConfigBuilder

reviewer = (
    AgentConfigBuilder.default()
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"], "requestTimeout": 45})
    .env.mode("sandbox")
    .env.paths([(Path("./repo"), False)])
)

reviewer.save("./presets/reviewer.json")
restored = AgentConfigBuilder.load("./presets/reviewer.json")
```

保存时以原子方式写入，权限设为 `0600`。文件里只记录四部分：`env`、`harness`、`provider_config`、`model`，不包含本机的数据根目录常量和 `clits`。保存不会清空原 Builder 的工具声明。

---

## 修改默认数据目录

默认情况下，全局配置文件、对话上下文和产品缓存分别存放在 `~/.agents/agentrig` 及其 `contexts`、`cache` 子目录下，对应 `EnvConfigBuilder` 的三个类常量：

- `EnvConfigBuilder.HOME`
- `EnvConfigBuilder.HOME_CONTEXTS`
- `EnvConfigBuilder.HOME_CACHE`

当你需要为测试套件或独立服务指定一套单独的数据目录时，在构建配置前调用 `EnvConfigBuilder.home(path)`，三个常量会同时更新为对应的 `Path`：

```python
from agentrig import EnvConfigBuilder

EnvConfigBuilder.home("/srv/review-bot/agentrig")
assert EnvConfigBuilder.HOME_CONTEXTS == EnvConfigBuilder.HOME / "contexts"
assert EnvConfigBuilder.HOME_CACHE == EnvConfigBuilder.HOME / "cache"
```

不要单独改写其中一个常量。`validate()` 和 `build()` 会检查三者是否保持父子关系，一旦不一致就会直接报错。已经构建好的 `AgentConfig` 会把构建瞬间的值冻结在自身内部，不受后续切换影响。

---

## 从已有配置或运行中的 Agent 派生

经常会遇到这种情况：刚用一套配置跑完分析，接下来想换个模型或者切到沙箱再跑一遍，但不想把原来的配置对象改坏。有两种安全的派生方式：

1. **从草稿派生**：`AgentConfigBuilder(base)` 独立复制配置和工具声明表，增删工具不影响原 `base`。
2. **从活着的 `Agent` 派生**：`AgentConfigBuilder(agent.cfg.builder)` 从构造时的蓝图快照派生，保留原始配置和工具声明，不带入运行期临时工作区、沙箱自动补充的系统路径和动态环境变量。

两种内存派生都保留工具类型和业务参数引用。例如，传入的队列仍是同一条队列，新 Agent 则会创建自己的工具实例。文件保存完全忽略 `clits`，从 `load()` 或 `default()` 开始时需要重新登记工具。

```python
next_builder = (
    AgentConfigBuilder(agent.cfg.builder)
    .harness.name("opencode")
    .harness.options({"permissions": {"bash": "allow"}})
)
```

如果更换了产品名，`harness.name(...)` 会自动清空之前设置的 `options`，防止把 Native 的选项错误地带进 OpenCode。

---

下一篇：[02. 执行、流式输出与取消](02-execution.md) ｜ 返回：[指南首页](README.md)
