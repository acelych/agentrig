# 01. 配置与模型发现

> 完整签名与校验规则见手册：[01. 配置构建器](reference/01-builders.md) 与 [02. 配置值与模型规格](reference/02-config-values.md)。

写 Agent 程序时，配置很容易变成一团乱麻：环境变量里写了一个密钥，本地配置文件里写了一个默认模型，代码里又改了一半参数。等到线上出问题，往往连“这一次到底连向哪个网关”都要翻半天日志。

AgentRig 用一个 `AgentConfigBuilder` 来管理这些配置。你可以从头填写，也可以读取已有的配置，在此基础上修改几个选项。等一切准备就绪，再把它交给 `Agent`。

## 从零开始配置一个 Agent

假设你刚刚安装好 AgentRig，准备使用一个兼容 OpenAI API 的模型服务。先从服务商那里拿到三样东西：

- 服务地址，例如 `https://example.org/v1`。
- API 密钥，用于身份验证。
- 你想使用的模型名称。

把下面的服务地址和 `your-model` 换成实际值。运行前，先把密钥存入环境变量 `MODEL_API_KEY`，这样就不必把它写进源码。

```python
import os
from agentrig import AgentConfigBuilder, ApiFormat, ModelSpec, ProviderSpec

# 这个模型服务在哪里，怎样连接它？
provider = ProviderSpec(
    "team",
    ApiFormat.OPENAI_COMPATIBLE,
    "https://example.org/v1",
    os.environ["MODEL_API_KEY"],
)

# 使用这个服务提供的哪个模型？
model = ModelSpec(provider.name, provider.api_format, "your-model")

# 把它们写进配置
builder = AgentConfigBuilder()
builder.harness.name("native")
builder.provider.provider(provider)
builder.provider.model(model)

builder.validate()
```

你可能注意到了，我们给这个模型服务起了个名字 `team`。这个名字由你决定。即使两个服务提供同名模型，`ModelSpec` 里的 `provider.name` 也能让 AgentRig 知道该连接哪一个。

`native` 是 AgentRig 自带的执行后端。它会在服务地址后追加 `/chat/completions`，所以只需填写 API 根地址。如果你已经在使用 OpenCode，后面我们还会介绍怎样沿用它的配置。

最后的 `validate()` 会检查配置是否合理。这一步不会向模型发送请求。

## 认识配置构建器

刚才我们只用到了 `harness` 和 `provider`。实际上，`AgentConfigBuilder` 提供了四个入口：

| 入口 | 负责什么 |
| --- | --- |
| `env` | Agent 在哪里工作，可以访问哪些文件和环境变量 |
| `provider` | 连接哪个模型服务，使用哪个模型 |
| `harness` | 由哪个执行后端驱动 Agent，以及如何配置它 |
| `clits` | 你的 Python 程序向 Agent 提供哪些自定义工具 |

### 读取和修改配置项

刚才我们用 `builder.provider.model(model)` 选好了模型。想确认现在选的是哪一个，调用时省略参数就行：

```python
print(builder.provider.model())  # 刚才选中的模型
print(builder.harness.name())    # native
```

Builder 的配置项有个小默契：**空手来，就看看当前值；带着值来，就把配置改好。** 例如，`mode()` 是读取，`mode("sandbox")` 是设置：

```python
print(builder.env.mode())  # 默认是 host
builder.env.mode("sandbox")
print(builder.env.mode())  # 现在是 sandbox
```

这套读写方式适用于下列三个子 Builder 的配置项：

| 子 Builder | 配置项 |
| --- | --- |
| `env` | `workspace`、`paths`、`env_vals`、`mode` |
| `provider` | `provider`、`model` |
| `harness` | `name`、`options` |

第四个入口 `builder.clits` 管理工具声明。用 `builder.clits.add()` 登记工具类型和业务参数，用 `builder.clits.tools()` 查看已登记的工具。完整示例见[自定义 CLI 工具](06-clitool.md)。

### 链式配置

回头看本章第一个例子，选择执行后端、登记模型服务和选择模型写了三行。每次设置配置项，方法都会返回 `builder` 本身，所以这三步也可以连起来写：

```python
builder = (
    AgentConfigBuilder()
    .harness.name("native")
    .provider.provider(provider)
    .provider.model(model)
)
```

这也解释了为什么要写两次 `.provider`：`provider(provider)` 返回的是整个构建器，下一步选择模型时，需要再进入一次 `provider`。读取配置项时，拿到的就是配置值，链式调用也就到此为止。

### 清空配置项

如果想取消刚才的模型选择，该怎么写？`model()` 只读取当前值，清空选择要显式传入 `None`：

```python
selected_model = builder.provider.model()  # 看看选了哪个模型
builder.provider.model(None)              # 清除模型选择

builder.env.workspace(None)               # 构建时自动分配临时工作区
```

只有允许清空的配置项才接受 `None`。例如，运行模式 `builder.env.mode()` 只能设为 `"host"` 或 `"sandbox"`。

### 执行后端选项的更新规则

假设你已经允许 OpenCode 执行命令，现在只想换一个审查助手。原来的权限会保留吗？

```python
review = AgentConfigBuilder().harness.name("opencode")
review.harness.options({"permissions": {"bash": "allow"}})
review.harness.options({"agent": "review"})
print(review.harness.options())  # 仍有 bash 权限和 npmOffline=True
review.harness.options({"permissions": {"read": "allow"}})
print(review.harness.options()["permissions"])  # 只剩 {'read': 'allow'}
```

`options()` 按顶层键更新。`{}` 什么也不改，写入 `permissions` 则替换整张权限表。要关闭工具，OpenCode 显式写 `{"permissions": "deny"}`，Native 写 `{"allowedTools": []}`。相比之下，`env_vals()` 和 `paths()` 写入时会替换整组值。

---

## 已有配置时，从哪里读取？

为了得到一份可以传给 `Agent(builder)` 的配置，有四种常用路径，分别对应不同的使用场景。

| 做法 | 入口 | 数据来源 | 适用场景 |
| --- | --- | --- | --- |
| 读取全局默认配置 | `AgentConfigBuilder.default()` | `~/.agents/agentrig/config.json` | 个人开发机，已经配好默认产品和模型 |
| 只读供应商并在线查模型 | `AgentConfigBuilder.getProviderList()` + `ProviderConfigBuilder` | 全局供应商列表 + 远端 `/models` 接口 | 服务端或多角色脚本，不想受全局默认模型影响 |
| 导入本机产品默认配置 | `builder.harness.default(target)` | 本机已安装产品的配置，如 `opencode.json` | 想直接沿用本机调好的 OpenCode 配置或 Native 默认选项 |
| 读写独立蓝图文件 | `builder.save(path)` / `AgentConfigBuilder.load(path)` | 任意指定路径的 JSON 文件 | 为不同角色保存私有预设，文件可能含密钥 |

### 方法一：读取全局默认配置

如果你已经用仓库里的 `./scripts/config.py` 配好了本机全局配置，直接调用 `AgentConfigBuilder.default()` 是最快的方式：

```python
from pathlib import Path
from agentrig import Agent, AgentConfigBuilder, AgentContext

builder = AgentConfigBuilder.default().env.workspace(Path.cwd())
with Agent(builder) as agent:
    result = agent.run(AgentContext(), [Path("README.md"), "从项目说明中找出示例入口"])
    print(result.status.name, len(result.getTurns()))
```

这里有两个不同的选择：`default()` 决定用哪个产品和模型，`workspace(Path.cwd())` 决定从哪里读 `README.md`。全局配置不会替你选定某个仓库。

如果本机 OpenCode 的权限和全局文件里的设置不同，哪份生效？`default()` 先导入选定产品的本机默认值，再以全局文件里的同名选项覆盖。例如，保存的 `permissions` 会**整体替换**导入的 `permissions`。省略字段、空字典和 `null` 的区别见[构建器手册](reference/01-builders.md#1-agentconfigbuilder)。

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

if not ProviderConfigBuilder.validate(spec):
    raise RuntimeError("供应商网关不可达")

remote_models = ProviderConfigBuilder.getProvidedModelList(spec)
selected = next((m for m in remote_models if m.name == "review-model"), None)
if selected is None:
    raise RuntimeError("请将 review-model 换成网关目录中实际可用的模型名")

builder = (
    AgentConfigBuilder()
    .provider.provider(spec)
    .provider.model(selected)
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"]})
)
```

上例假设 `corp-gateway` 是 OpenAI 兼容网关。`validate(spec, selected)` 可以核对模型是否在目录中，不能证明推理一定成功。默认 `fetch_details=False` 会被动提取 `/models` 响应中自带的 `context_window`/`max_tokens` 扩展字段，不发额外请求；需要尽量补齐缺失的推理档位和 token 上下限时传 `fetch_details=True`。它会先向每个模型发送带无效推理档位的 400/422 探测请求（网关若忽略该参数就可能计费），若仍有缺失字段再查询 `https://models.dev/api.json` 与本机已导出 `HarnessFactory.getProvidedModelList()` 兜底（外部查询与本地兜底失败均静默降级）。探测到 `"high" in selected.efforts` 时，可用 `selected.selectEffort("high")` 得到新规格。

如果你想知道的是本机 OpenCode 能选哪些模型，请看下一节。它的模型目录还可能包含本机配置的声明，与单个网关返回的列表不同。

### 方法三：导入本机产品的默认配置

`harness.name(...)` 选择 Harness 并补齐非交互选项。例如选择 OpenCode 就会设置 `npmOffline=True`，但不会读取本机的模型和权限。`harness.default(...)` 还会按所选 Harness 的规则导入本机配置。

如果你本机安装了 OpenCode 并且已经调好了配置，可以直接调用 `builder.harness.default(...)`，传入产品名字符串或对应的工厂类。若省略参数，它会沿用构建器当前的 `harness.name()`，空白构建器下即落到 `"native"`：

```python
from agentrig import AgentConfigBuilder
from agentrig.harness import OpenCodeHarnessFactory

# 导入本机模型与权限，按非交互规则处理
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
    .provider.provider(spec)
    .provider.model(selected)
)
```

注意第二段代码里的书写顺序：`.provider.provider(...).provider.model(...)` 必须放在 `.harness.default("opencode")` 之后。因为导入本机 OpenCode 默认配置时，为了避免残留旧的自定义网关，它会先清空 `provider` 再写入本机解析出的选项与模型。AgentRig 不等待人类审批，因此 OpenCode 默认导入会将所有 `"ask"` 转为 `"allow"`，保留显式 `"deny"`，并禁用 `question` 工具；本机没有权限声明时采用允许默认值。`AgentConfigBuilder.default()` 自动完成产品导入后，再应用 AgentRig 保存的供应商和模型。

`harness.default(...)` 直接更新当前 Builder。想保留原配置，先用 `trial = AgentConfigBuilder(builder)` 派生，再在 `trial` 上导入。OpenCode 读取本机全局及显式指定的 JSON／JSONC 文件；`host` 模式下匹配默认模型时可能启动原生 CLI。无效权限会告警并回退为拒绝，默认模型无法匹配时会告警并保持未选中。

### 方法四：保存和加载独立的预设文件

全局配置文件 `~/.agents/agentrig/config.json` 之所以只存供应商列表、默认 Harness、默认模型和跨产品抽象开关（`default_auto_compact`、`default_auto_prune`、`default_allow_commands`、`default_allow_web`、`default_allow_subagents`），是因为这些属于跨任务共用的模型与后端基线，统一维护后就能让下游任务拿到就跑；而产品私有 `options`、`workspace`、`paths`、`env_vals` 和 `mode` 随具体任务或产品变化，放在全局文件里反而容易互相干扰，因此刻意不写入其中。

如果你需要把某个具体角色（比如只读代码审查员）的环境、产品和模型配置存下来反复使用，可以用 `save(path)` 和 `load(path)`：

```python
from pathlib import Path
from agentrig import AgentConfigBuilder

reviewer = (
    AgentConfigBuilder.default()
    .harness.name("native")
    .harness.options({"allowedTools": ["run_command"]})
    .env.mode("sandbox")
    .env.paths([(Path("./repo"), False)])
)

reviewer.save("./presets/reviewer.json")
restored = AgentConfigBuilder.load("./presets/reviewer.json")
```

这里假定默认配置提供了 Native 兼容的模型和网关。保存时以原子方式写入，权限设为 `0600`。文件里只记录四部分：`env`、`harness`、`provider_config`、`model`，不包含本机的数据根目录常量和 `clits`。保存不会清空原 Builder 的工具声明。供应商密钥和显式环境变量会写入文件，不要把这份文件提交到项目仓库。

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

**自己验证**：把上面的 `review` 复制一份，在副本上切换为 `native`。检查原配置里的 `permissions` 是否保留、副本里是否还有 `npmOffline`。这一步不调用模型。

下一篇：[02. 执行、流式输出与取消](02-execution.md) ｜ 返回：[指南首页](README.md)
