# 配置建模收口重构计划（交付清单）

> 本文档为 AgentRig 配置构建器与 `home` / `default` / `ProviderSpec` 边界重构的交付任务书。
> 模型与契约文档（[docs/mmds/agent-class-model.mmd](docs/mmds/agent-class-model.mmd)、[docs/AGENT.md](docs/AGENT.md)、[docs/PHILOSOPHY.md](docs/PHILOSOPHY.md)、[docs/GUIDE.md](docs/GUIDE.md)、[README.md](README.md)）已按本计划先行同步，交付团队严格以文档与本清单为准落地代码与测试。

---

## 一、变更目标总览

1. **`home` 扶正为 `EnvConfigBuilder` / `EnvConfig` 的公开一等静态字段**（不许私有 `_adapter_home`），彻底消除 `adapterDirectory` / `directory` / `contextDirectory` 绕路方法。
2. **恢复显式、所见即所得的 `default()` 语义**：
   - `AgentConfigBuilder.default()`：从默认 `home`（`~/.agents/agentrig`）读取默认静态配置；
   - `AgentConfigBuilder.load(home)`：从显式指定的外部目录读取静态配置；
   - `acb.harness.default(target=None)`：接收产品名 `str`、工厂类 `type[HarnessFactory]` 或省略（使用当前 `_name`），显式校验对应工厂并执行一次“读取本机产品真实配置 → 注入 `acb`”流程；
   - 移除 `acb.harness.factory()`，`acb.harness.name(value)` 同时支持 `str | type[HarnessFactory]`。
3. **`ProviderSpec` 自包含 `name` + 静态资源读取入口**：
   - `ProviderSpec` 新增一等字段 `name: str`；
   - `AgentConfigBuilder.getProviderList(home=None) -> list[ProviderSpec]` 提供不构造完整 Builder 的静态 provider 资源读取。
4. **清理 `AgentConfigBuilder` 历史遗留的复杂管理方法**：
   - 移除 `adapterDirectory`、`directory`、`contextDirectory`（含 `AgentConfig.contextDirectory`）、`publishedDocument`；
   - 移除 `loadFrom`、`createFrom`、`updateFrom`、`saveTo` 与 `AgentConfigRequestError`，统一收口为 `default()`、`load(home)`、`save(home=None, *, expectedRevision=None, overwrite=False)`。

---

## 二、逐模块代码改动清单

### 1. `agentrig/utils/config.py` & `agentrig/utils/__init__.py` & `agentrig/__init__.py`

- [x] **移除 `AgentConfigRequestError`**，并从 `agentrig/utils/__init__.py` 与 `agentrig/__init__.py` 的 `__all__` 中删除；保留 `AgentConfigConflict`。
- [x] **`ProviderSpec` 新增 `name: str` 字段**（首位字段）：
  ```python
  @dataclass(frozen=True)
  class ProviderSpec:
      name: str
      api_format: ApiFormat
      gateway: str
      api_key: str = field(repr=False)
      models: tuple[ModelSpec, ...] = ()
  ```
  - `__post_init__` 中校验 `ProviderConfig.validateName(self.name)`；
  - 校验每个 `model.provider == self.name` 且 `model.api_format == self.api_format`。
- [x] **`ProviderConfig.__init__(providers=None)`**：
  - 同时兼容 `Mapping[str, ProviderSpec]`（要求每个 `key == spec.name`，不一致抛 `ValueError`）与 `Sequence[ProviderSpec]`（按 `spec.name` 建索引，重复 `name` 抛 `ValueError`）。
- [x] **`EnvConfig` 新增公开冻结字段 `home: Path`**：
  - 提供静态/类辅助方法 `defaultHome() -> Path`（**运行时动态计算 `Path.home() / ".agents" / "agentrig"`**，禁止模块导入期缓存，确保测试中 `monkeypatch` `HOME` 生效）；
  - 构造参数新增 `home=None`（`None` 时取 `defaultHome()`，显式传入按公共路径规则 `str | Path` 校验转 `Path`，拒绝空字符串，不做 `expanduser` / `resolve`）；
  - 暴露只读属性 `env.home -> Path`；
  - **安全红线**：`env.home` 绝不并入 `runtime_paths` 沙箱白名单。
- [x] **`AgentConfig` 清理**：
  - `_create` 不再接收 `adapter_home` 参数；
  - 删除 `AgentConfig._adapter_home` 与 `AgentConfig.contextDirectory()`。

### 2. `agentrig/utils/configbuilder.py`

- [x] **`EnvConfigBuilder`**：
  - 新增私有 `-_home: Path`（构造默认 `EnvConfig.defaultHome()`）；
  - 新增同名 callable 方法 `home(self, value=_UNSET)`：无参返回 `self._home`，传参按公共路径规则校验后写入并返回 `self._root`；拒绝 `None` 与空字符串。
- [x] **`ProviderConfigBuilder`**：
  - `providers(self, value=_UNSET)` 兼容接收 `Mapping[str, ProviderSpec]` 与 `Sequence[ProviderSpec]`；无参仍返回 `dict[str, ProviderSpec]` 浅拷贝。
- [x] **`HarnessConfigBuilder`**：
  - 删除公开 `factory()` 方法；保留受保护/内部 `_resolveFactory(target=None)` 供内部 `name()` / `default()` / `validate()` / `build()` 与 `Agent.__init__` 解析；
  - `name(self, value=_UNSET)` 支持 `str | type[HarnessFactory]`：
    - 传 `type` 时校验它是 `agentrig.harness.__all__` 导出的非抽象 `HarnessFactory` 具体子类并取出 `cls.name`；否则报错且不改状态；
    - 有效产品名变化时仍原子清空 `self._options`，相同则保留；
  - 新增 `default(self, target=None) -> AgentConfigBuilder`：
    - `target` 可为 `str`、`type[HarnessFactory]` 或 `None`（省略时使用当前 `self._name`）；
    - 先解析并核验 `agentrig.harness.__all__` 中唯一匹配的 `HarnessFactory`（找不到或非法直接抛出 `ValueError` / `TypeError`，不改状态）；
    - 若目标名与当前不同，按 `name()` 规则切换并清空旧 `_options`；
    - 调用 `factory.default(self._root)` 显式注入本机默认配置，返回 `self._root`。
- [x] **`AgentConfigBuilder` 清理与重构**：
  - 删除 `adapterDirectory`、`directory`、`contextDirectory`、`publishedDocument`、`_published_document`、`_adapter_home`；
  - 删除 `loadFrom`、`createFrom`、`updateFrom`、`saveTo` 及 `validateCandidate` 相关逻辑；
  - `AgentConfigBuilder(source)` 1:1 复制 `env.home`、`env.workspace`、`env.paths`、`env.env_vals`、`env.mode`、`harness.name`、`harness.options`、`provider.providers`、`model`（不再读取 `source.directory()` 或 `source.contextDirectory().parent`）；
  - 加载或发布所得 Builder 以私有 `_revision_home` 保存当时解析出的稳定目录身份并将 revision 绑定到来源配置；派生 Builder 不复制该发布身份，修改 `env.home` 或切换工作目录不转移 revision；
  - `default(cls) -> AgentConfigBuilder`（类方法）：从 `EnvConfig.defaultHome()` 读取 `config.json`，等价于 `cls.load(EnvConfig.defaultHome())`；
  - `load(cls, home) -> AgentConfigBuilder`（类方法）：要求显式传入 `home: str | Path`（拒绝 `None` / 空串），读取 `Path(home) / "config.json"`，解析 `provider_config`（由外层 key 填充 `ProviderSpec.name`）、`default_harness`、`default_model`、`default_options`、`revision`，并设置 `builder.env.home(home)`；**磁盘 JSON 格式保持 100% 向后兼容**；
  - `getProviderList(home=None) -> list[ProviderSpec]`（静态方法）：`home=None` 取 `EnvConfig.defaultHome()`，读取并严格校验 `home / "config.json"`，仅返回 `list[ProviderSpec]`（不构造完整 Builder，不注入 `default_*`）；
  - `save(self, home=None, *, expectedRevision=None, overwrite=False) -> AgentConfigBuilder`（实例方法）：
    - `home=None` 时使用 `self.env.home()`；
    - 复用 `.config.lock`（`0700` 目录 / `0600` 锁与文件）、`fsync` + 同目录 `os.replace` 原子替换；
    - `expectedRevision=None` 时仅创建缺失目标，或按加载来源 revision 更新；显式整数要求锁内 revision 匹配；仅显式 `overwrite=True` 表示调用方有意无版本门禁覆盖；冲突抛 `AgentConfigConflict`；
    - 序列化当前 Builder 的 `provider_config`、`default_harness`（`self.harness.name()`）、`default_model`（`None` 或 `model.toJson()`）、`default_options`（`self.harness.options()`）与新 `revision`；
    - 返回带目标 `env.home` 与新 `revision` 的新 Builder，原 Builder 保持不变。

### 3. `agentrig/harness/`（`base.py`、`native/runtime.py`、`entry/opencode.py`）

- [x] **`HarnessFactory`**（[agentrig/harness/base.py](agentrig/harness/base.py)）：
  - 新增类方法：
    ```python
    @classmethod
    @abstractmethod
    def default(cls, builder: AgentConfigBuilder) -> None:
        raise NotImplementedError
    ```
- [x] **`NativeHarnessFactory.default(cls, builder)`**（[agentrig/harness/native/runtime.py](agentrig/harness/native/runtime.py)）：
  - 显式写入 Native 的标准默认选项：`builder.harness.options({"requestTimeout": 60, "allowedTools": []})`；
  - 不伪造 `provider` 或 `model`（若调用方未提供，后续 `validate()` 照常明确报错）。
- [x] **`OpenCodeHarnessFactory.default(cls, builder)`**（[agentrig/harness/entry/opencode.py](agentrig/harness/entry/opencode.py)）：
  - 按 OpenCode 本机配置优先级读取真实配置文件：先看 `builder.env.env_vals().get("OPENCODE_CONFIG")`（若设置则必须为可读文件，否则报错），未设置则按宿主 `OPENCODE_CONFIG` / `$XDG_CONFIG_HOME/opencode/opencode.json` / `~/.config/opencode/opencode.json` 查找；
  - 若找不到本机配置文件，发出明确 `warnings.warn`（或按实现可清晰提示未发现本机 OpenCode 配置，并保持非交互安全默认值 `permissions: "deny"`）；
  - 若读到本机配置文件：
    - 解析并校验 JSON，将本机声明的默认项显式注入 `builder`：
      - `agent`（字符串）→ 写入 `options["agent"]`；
      - `permission` → 仅保留非交互合法的 `"allow"` / `"deny"`（若含 `"ask"` 则发出告警并不写入 `"ask"`，避免后续 `validate()` 踩雷，或仅提取合法项并以 `"deny"` 兜底）；若未配置则显式写入 `options["permissions"] = "deny"`；
      - `model`（`"provider/model"` 字符串）→ 若可通过 `cls.getProvidedModelList()`（或配置中的自定义 provider）解析出精确匹配的 `ModelSpec`（含 `variant` 对应 `effect` 时），显式写入 `builder.model(spec)`；若解析失败或非受支持 adapter，发出明确警告而不静默伪造 `ModelSpec`。
  - **关键边界**：不调用 `harness.default()` 时，OpenCode 的既有零配置运行行为不受影响。
  - sandbox 模式不在构建期直接执行 OpenCode 产品进程；模型目录发现跳过，版本探测延后到 Harness 经 `Execution` 执行。

### 4. `agentrig/agent.py`

- [x] `Agent.__init__` 改用 `builder.harness._resolveFactory()`（因公开 `factory()` 已移除）。
- [x] `Agent._contextDirectory()` 改为 `return self._cfg.env.home / "contexts"`（不再依赖 `self._cfg.contextDirectory()`）。

### 5. `scripts/config.py`

- [x] 去除对 `AgentConfigRequestError`、`adapterDirectory`、`publishedDocument`、`loadFrom`、`createFrom`、`updateFrom`、`builder.harness.factory()` 的依赖：
  - 目录解析改用 `Path(root) if root else EnvConfig.defaultHome()`；
  - 加载改用 `AgentConfigBuilder.load(directory)`（默认目录直接 `AgentConfigBuilder.default()`）；
  - 保存统一改为修改 Builder 对象后调用 `builder.save(expectedRevision=...)`（首次创建省略 `expectedRevision`，已有配置传当前 revision）；
  - `ProviderSpec` 构造补上传入 `name`；
  - 展示脱敏 JSON 直接从当前 Builder 字段组装（不再读 `publishedDocument()`）；
  - 查询当前 harness 的 `validate.__doc__` 与 `getProvidedModelList()` 改为直接从 `discover_harness_factories()` 映射表按 `name` 查找。

---

## 三、测试更新与验证清单

- [x] `tests/harness/test_structure.py`：
  - 更新 `HarnessFactory.__abstractmethods__ == {"validate", "default", "createHarness"}`；
  - 确认 `AgentConfigRequestError` 不再出现在 `agentrig.__all__`；
  - 确认 `HarnessConfigBuilder` 无公开 `factory` 方法、`AgentConfigBuilder` 无 `adapterDirectory` / `directory` / `contextDirectory` / `publishedDocument` / `loadFrom` / `createFrom` / `updateFrom` / `saveTo`。
- [x] `tests/agent/test_utils_configuration.py` & `tests/agent/test_utils_finalized.py` & `tests/agent/test_store.py` & `tests/agent/test_agent.py`：
  - 迁移全部 `createFrom`/`updateFrom`/`loadFrom`/`saveTo` 用例至 `default()` / `load(home)` / `save(home, expectedRevision=...)`；
  - 新增测试：`env.home` 读写、默认值随 `HOME` 环境变量生效、`toBuilder()` 1:1 还原、`env.home` 不进入 sandbox `runtime_paths`；
  - 新增测试：`ProviderSpec.name` 校验、`ProviderConfig` 兼容列表与映射、`AgentConfigBuilder.getProviderList(home)` 静态读取（不带 `default_*`）；
  - 新增测试：`harness.name(NativeHarnessFactory)` / `harness.name(OpenCodeHarnessFactory)` 类型输入与未导出类拒绝；
  - 新增测试：`harness.default("native")`、`harness.default(OpenCodeHarnessFactory)`、未知名称/非法类型报错。
- [x] `tests/harness/native/test_factory_contract.py` & `tests/harness/entry/test_opencode.py`：
  - 覆盖 `NativeHarnessFactory.default(builder)` 与 `OpenCodeHarnessFactory.default(builder)`（含本机配置文件存在、缺失、含 `"ask"` 权限与含 `model` 映射场景）。
- [x] 全量验收命令与审查门槛：
  1. `python -m pytest -q`（含 [tests/test_design_rules.py](tests/test_design_rules.py) 在内的全部默认 unit / integration / e2e 套件通过）；
  2. `scripts/config.py` 与 `scripts/setup.py` 端到端冒烟测试通过；
  3. 按 [AGENTS.md](AGENTS.md) 派发双独立审查子代理（“设计模式与产品审美审查” + “代码与设计文档符合性核对”）并完成主代理交付自检。

---

## 四、补充收口：统一 `harness.default` 覆盖语义

- [x] **`HarnessConfigBuilder.default(target=None)`**（[agentrig/utils/configbuilder.py](agentrig/utils/configbuilder.py)）：
  - 仍禁止 `Factory.default` 改写 `env.*`（`home`/`workspace`/`paths`/`env_vals`/`mode`），但允许按 ACB 覆盖语义覆盖提交 `provider`（连同 `harness.name`、`harness.options`、`model`）。
- [x] **`OpenCodeHarnessFactory.default(cls, builder)`**（[agentrig/harness/entry/opencode.py](agentrig/harness/entry/opencode.py)）：
  - 遵循统一覆盖语义：删掉“保留旧 provider / 尝试兼容保留旧 model / 报不兼容错误”的分支，直接执行 `builder.provider.providers({})`、`builder.harness.name(cls.name)`、`builder.model(selected)`、`builder.harness.options(options)`；
  - 若调用方希望在 OpenCode 默认选项基础上使用自定义 provider 与模型，在 `.harness.default("opencode")` 之后继续链式 `.provider.providers(...).model(...)` 覆盖即可。
- [x] **对应测试更新**：
  - [tests/harness/entry/test_configuration.py](tests/harness/entry/test_configuration.py) 与 [tests/agent/test_utils_configuration.py](tests/agent/test_utils_configuration.py)：更新 `OpenCodeHarnessFactory.default` 的 provider/model 覆盖断言与 `HarnessConfigBuilder.default` 仅禁止修改 `env` 的断言。

---

## 五、最终收口：`save(path)`/`load(path)` 解耦与清理 `AgentConfigConflict`/`revision`

- [x] **文档与 UML 同步**：
  - [docs/mmds/agent-class-model.mmd](docs/mmds/agent-class-model.mmd)、[AGENTS.md](AGENTS.md)、[README.md](README.md)、[docs/PHILOSOPHY.md](docs/PHILOSOPHY.md)、[docs/GUIDE.md](docs/GUIDE.md)、[docs/AGENT.md](docs/AGENT.md) 全部同步更新：移除 `AgentConfigConflict`、配置 `revision`、`_revision_home`、`expectedRevision`、`overwrite`、`.config.lock`，明确区分全局默认 `~/.agents/agentrig/config.json`（只读 `default()` / `getProviderList(home=None)`，由 `scripts/config.py` 维护）与独立 Builder 蓝图文件（`save(path)` / `load(path)` 全量序列化全部静态字段）。
- [x] **代码与脚本清理**：
  - [agentrig/utils/config.py](agentrig/utils/config.py)、[agentrig/utils/__init__.py](agentrig/utils/__init__.py)、[agentrig/__init__.py](agentrig/__init__.py)：彻底删除 `AgentConfigConflict`。
  - [agentrig/utils/configbuilder.py](agentrig/utils/configbuilder.py)：删除 `fcntl`、`_revision`、`_revision_home`、`revision`、`_publicationLock`、`expectedRevision`、`overwrite`；`default()` 与 `getProviderList(home=None)` 读取无 `revision` 的全局 `config.json`；`save(path) -> None` 与 `load(path) -> AgentConfigBuilder` 全量序列化并无损恢复 `env`（`home`/`workspace`/`paths`/`env_vals`/`mode`）、`harness`（`name`/`options`）、`provider_config`、`model`，采用 `0600` 原子替换且拒绝目录与符号链接。
  - [scripts/config.py](scripts/config.py)：移除 `AgentConfigConflict` 与 `revision`，直接原子读写 `~/.agents/agentrig/config.json`（或 `--root <dir>/config.json`），经 `AgentConfigBuilder` / `ProviderSpec` / `ModelSpec` / `HarnessConfig` 校验。
- [x] **测试与验收**：
  - [tests/harness/test_structure.py](tests/harness/test_structure.py)、[tests/agent/test_store.py](tests/agent/test_store.py)、[tests/agent/test_utils_configuration.py](tests/agent/test_utils_configuration.py)、[tests/agent/test_utils_finalized.py](tests/agent/test_utils_finalized.py) 全部更新并通过回归、设计规则检查、脚本冒烟测试与双独立审查。
