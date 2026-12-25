# 06. Harness 适配清单与踩坑档案

> 本文件面向新 Harness 接入与现有产品维护者，记录 AgentRig 适配外部执行后端（OpenCode、Codex、Native 及未来产品）的**必做基线**、**设计考量**与**真实踩坑档案**。每遇到一次新的线上或适配坑，直接追加到对应章节，避免同类问题在下一个产品重演。
>
> - 接入入门教程：[05. 接入新的 Harness 产品](../05-extending-harness.md)
> - 公开基类与内置产品契约：[05. Harness 扩展契约与内置产品](05-harness-contracts.md)
> - 全局架构边界：[docs/AGENT.md](../../AGENT.md)

---

## 一、必做清单（新 Harness 验收最低基线）

接入任何新 Harness 前，逐项核对以下 8 条；缺少任一条都不算完成适配：

1. **四件套边界与显式发现**
   - 成组提供 `XxxHarnessFactory`、`XxxHarness`、`XxxSerializer`、`XxxContext`，导出到 `agentrig.harness.__all__`，按唯一 `Factory.name` 匹配；
   - 禁止全局注册表、名称映射表或插件加载器；`Factory` 不进入 `AgentConfig`，也不由 `Agent` 长期持有；
   - 同步更新 [docs/mmds/agent-class-model.mmd](../../mmds/agent-class-model.mmd)，确保 `tests/test_design_rules.py` 与 `tests/test_class_model_parity.py` 0 报错、0 冗余边警告。

2. **5 项抽象配置投影与 Fail-Closed 校验**
   - 完整承接 `HarnessConfig` 的 5 项三态开关（`bool | None`）：`auto_compact`、`auto_prune`、`allow_commands`、`allow_web`、`allow_subagents`；
   - `setCfgBuilderOptions(cfg_builder, default=...)` 负责为本产品设好适合 AgentRig 非交互、无损运行的初始组合（例如 OpenCode 设 `auto_prune(False)`、`npmOffline=True`、把本机 `"ask"` 转 `"allow"` 并禁用 `question`）；
   - `canCfgBuilderWorks(builder)` 必须 Fail-Closed：产品不支持的取值（如 `auto_prune=True`、Native 的 `auto_compact=True`、Codex 的 `allow_subagents=True`）或抽象开关与产品专属 `options` 矛盾时，一律直接抛 `ValueError`，绝不静默忽略。

3. **零残留与无状态不变量**
   - 外部 CLI 只能作为无状态计算引擎使用；一次运行结束后，**不得**向宿主本地数据库（如 `opencode.db`）、全局会话目录（如 `~/.codex/sessions/`）或工作区遗留任何临时文件或会话记录；
   - `AgentContext` 是唯一持久化会话真相源；单轮运行目录必须放在受控 cache/临时目录内并在 `finally` 彻底清理。

4. **真实终态裁定与 `Status.desc` 诊断直传**
   - 按产品协议的真实完成标志裁定 `SUCCEEDED` / `FAILED`，绝不把进程退出码 `0` 等同于成功；
   - 上下文窗口溢出统一复用 `api_format.isContextOverflow(code, message)` 返回 `Status.FAILED_CONTEXT_OVERFLOW`（驱动 `memrecall` 等外部 `CliTool` 接管续跑）；
   - 流式与导出核验不一致、导出失败或事件协议损坏，返回 `Status.FAILED_CONTEXT_VERIFY`；
   - 所有复杂失败路径必须通过 `Status.XXX("stage=...; <原文错误>")` 附带清晰的单行诊断文本，**不得吞掉异常或退出码**；
   - `Status` 是不可变 `int` 值对象，代码与测试中一律用 `==` / `!=` 比较，禁止用 `is Status.XXX`。

5. **实时流式交付与幂等去重**
   - 长会话中每完成一个工具调用或中间推理，必须及时 `emit` 给 `AgentResult` 迭代器，避免下游干等数十分钟后瞬间刷屏；
   - 若同时存在实时流与收尾导出（如 OpenCode），必须按稳定身份去重，保证 `actx.turns` 与 `result.getTurns()` 零重复且保持严格时间顺序。

6. **无总超时与可取消**
   - 主推理循环与工具执行**不设总运行时限**，也不默认自动重试；
   - `Execution.execute(..., timeout=...)` 仅用于 `--version`、`models`、`import`/`export` 等确定性有界辅助步骤；
   - 必须响应 `execution.cancellationRequested()`，取消时及时终止子进程并返回 `Status.CANCELLED`（不得因收尾清理成功而反手返回 `SUCCEEDED`）。

7. **非交互运行与沙箱兼容**
   - 彻底关闭产品交互式审批提示（如 OpenCode 禁用 `question`、Codex 固定 `approval_policy = "never"`）；
   - `sandbox` 模式下只声明精确的只读 `getRequiredPaths()` 与独占可写 `getOwnedPaths()`，绝不授权整个 `$HOME` 或 `HOME_CACHE`；
   - 若外部 CLI 自带沙箱（如 Codex `workspace-write`），在 AgentRig 外层 `bwrap` 沙箱下必须妥善映射以避免嵌套沙箱冲突；
   - 凭据（`api_key`、自定义 `headers`）优先走单次命令环境变量或隔离 stdin 透传，避免明文落盘。

8. **版本声明与分层回归**
   - 若依赖外部 CLI，在 `pyproject.toml` 的 `[tool.agentrig.external-dependencies]` 与 `README.md` 声明已验证的版本区间；
   - 必须提供单元测试 + 本地替身（`fake_model` / loopback HTTP server）集成/E2E 回归，不得依赖开发者个人账号或把替身测试当作真实模型实测。

---

## 二、设计时必须提前想清楚的 5 个问题

1. **历史如何无损注入与导出？**
   - CLI 是否支持无状态单轮注入（如 OpenCode `import`/`export`、Codex `--ephemeral` + 最小 `rollout-*.jsonl`）？多轮重放时 `Prompt`、`Answer`、`Reasoning`、`ToolCall`、`Compaction`、图片/PDF 附件如何一一映射？不能无损表达的类型必须在 `serialize()` 明确抛 `NotImplementedError`。
2. **自定义 `ProviderSpec` 与 `headers` 如何投影？**
   - 是否支持自定义 `gateway`、`api_key` 和任意 `headers`？协议端点是 Responses API（`ApiFormat.OPENAI`）还是 Chat Completions（`ApiFormat.OPENAI_COMPATIBLE`）？
3. **产品的后台自动行为会不会篡改已交付历史？**
   - 自动压缩（`auto_compact`）、自动裁剪旧工具输出（`auto_prune`）、自动加载子目录指令（如 `AGENTS.md`）、自动重试、自动联网搜索——逐项查清默认行为并在配置投影中显式接管或 Fail-Closed。
4. **`token_usage` 从哪里拿？**
   - 能否拿到真实且准确的总 token 用量？拿不到时宁可返回 `None`，绝不拿字符估算冒充真实 `token_usage`。
5. **CLI 升级后哪些字段最容易漂移？**
   - 区分**语义字段**（入参、状态、错误、截断/裁剪标志）与**展示/遥测字段**（`preview`、`display`、`filediff`、`count`、`description` 等），避免小版本升级导致标准工具大面积降级。

---

## 三、真实踩坑档案（持续更新）

### 坑 1：OpenCode 默认开启后台 `prune`，长会话中途篡改旧工具导致 `FAILED_CONTEXT_VERIFY`
- **现象**：长任务跑到 80+ 次工具、15 万 token 后，运行结束报 `FAILED_CONTEXT_VERIFY` 且 `answers=0`。
- **根因**：OpenCode 默认 `compaction.prune = true`，会在后台原地给早期工具写入 `state.time.compacted` 并清空输出；而 `OpenCodeHarness.run()` 漏写了 `compaction.prune = False`，导致收尾 `export` 与运行中流式缓存的 `observed_parts` 做 `jsonEqual()` 核对失败。
- **教训与对策**：
  - 将 `auto_prune` 抽象进 `HarnessConfig`，在 `OpenCodeHarnessFactory.setCfgBuilderOptions()` 默认设为 `False`，运行期强制投影 `compaction.prune = False`；
  - 接入任何新 CLI 前，必须盘点其所有后台“省 token”机制（prune / micro-compaction / truncate-to-file）。

### 坑 2：外部 CLI 往本机数据库/会话目录写垃圾
- **现象**：运行 OpenCode 后宿主 `opencode.db` 多出残留 session；Codex 默认往 `~/.codex/sessions/` 落盘会话文件。
- **教训与对策**：每轮分配独立的隔离目录（OpenCode 隔离 `HOME`/`XDG_*`/`TMPDIR`；Codex 隔离 `CODEX_HOME` + `--ephemeral`），在 `finally` 彻底清理，并用集成测试断言宿主目录零变化。

### 坑 3：工具 `state.metadata` 写死白名单，小版本升级标准工具全掉进 `CustomToolCall`
- **现象**：OpenCode 1.19.4–1.19.5 中，`read`（100%）、`edit`（100%）、`glob`（100%）以及带 `description` 的 `bash` 全部降级成 `CustomToolCall`。
- **根因**：上游把 `state.metadata` 当作开放的 UI/遥测展示袋，小版本新增了 `preview`、`display`、`loaded: []`、`filediff`、`truncated: false`、`count` 等派生字段，而 `serializer.py` 用 `set(metadata) - allowed_metadata` 一刀切拒收。
- **教训与对策**：采用**“语义字段严格校验 + 显式拒绝已知有损标志（如 `replaceAll=True`、`timeout`、非空 `read.metadata.loaded`、不可截断工具 `truncated=True`、`outputPath`、`time.compacted`）+ 放行纯展示 `metadata` + `standardToolState` 往返校验”**，并用真实本机 CLI loopback 抓包锁死回归。

### 坑 4：Diff 行号匹配只认整行替换，真实多行 `edit` 全军覆没
- **现象**：放行 `edit` 的 `metadata` 后，生产日志里 27/27 次 `edit` 仍全掉进 `CustomToolCall`。
- **根因**：模型调 `edit` 几乎必带未改动的上下文行（或行内子串替换、同 hunk 多处改动），unified diff 只对实际变动行标 `-`/`+`，原 `editLine()` 只比对 `-`/`+` 行与 `oldString`/`newString` 必然失败。
- **教训与对策**：按 hunk 重建完整旧文本（` ` + `-` 行）与新文本（` ` + `+` 行），验证 `before -> after` 唯一替换并计算精确起始行号。

### 坑 5：流式 NDJSON 分不清压缩摘要与普通回答；思考模型摘要还带 `reasoning`
- **现象**：
  1. 在 `receive()` 中见到 `text` 就立即 `emit` 为 `Answer`，导致 `auto_compact=True` 时把不带 `summary` 标记的压缩摘要误发成 `Answer`；
  2. 思考模型（如 `deepseek-v4.1-flash`）生成压缩摘要时消息含 `[reasoning, text]`，被 `serializer.py` 拒收报 `UNSUPPORTED`。
- **教训与对策**：
  - 仅对已确认含 `tool` 的消息在 `receive()` 阶段按序冲刷 `text`/`reasoning`/`tool` 实现实时交付，纯文本消息留给收尾 `export` 核验；
  - 解析压缩摘要时忽略思考模型的 `reasoning` 草稿 part，只要存在唯一有效 `text` 摘要即可。

### 坑 6：非流式单次 HTTP 设默认超时，强杀慢推理模型
- **现象**：Native 默认 `requestTimeout=60` 秒，遇到思考超过 1 分钟的模型直接被 `SIGKILL` 报 `Status.TIMEOUT`。
- **根因**：非流式 HTTP 的读超时实际上等价于“模型思考 + 完整生成总超时”，违背无总超时原则。
- **教训与对策**：彻底移除 Native 的 `requestTimeout`，主推理路径不设强制超时，取消权统一归 `agent.cancel()`。

### 坑 7：传输层拦截 HTTP 413 导致上下文溢出分支不可达
- **现象**：网关返回 HTTP 413 上下文溢出时，Native `transport.py` 只放行 `(400, 415, 422)`，导致 `runtime.py` 里的 413 溢出分支成为死代码。
- **教训与对策**：传输层必须把 `413` 透传给运行时；三家产品的上下文溢出词表统一收口到 `ApiFormat.isContextOverflow(code, message)`。

### 坑 8：嵌套沙箱冲突与 `bwrap` 符号链接/父子挂载冲突
- **现象**：
  1. Codex 默认 `workspace-write` 嵌套进外层 `bwrap` 会因命名空间冲突失败；
  2. `Execution.buildCommand()` 将 `PATH` 目录作为 `--ro-bind` 挂入时，若 `merged` 里已有只读子文件或双层符号链接（如 `~/.local/bin/codex -> .../current/bin/codex -> .../releases/.../bin/codex`），`bwrap` 报 `Can't create file at ...`。
- **教训与对策**：
  - Codex 在 `env.mode == "sandbox"` 时自动把 `workspace-write` 映射为 `danger-full-access`（由外层 `bwrap` 承担隔离）；
  - `bwrap` 自动只读挂载父目录时，若存在可写或符号链接子项则跳过父目录挂载，否则清理冗余的只读普通子项。

### 坑 9：把产品专属 `options` 固化进全局 `config.json`
- **现象**：`writeHomeConfig()` 曾把 OpenCode 的 `npmOffline`/`permissions` 写进 `~/.agents/agentrig/config.json` 的 `default_options`，导致本机 OpenCode 配置更新失效且与抽象开关冲突。
- **教训与对策**：全局 `config.json` 只存跨产品基线（`provider_config`、`default_harness`、`default_model` 和 5 个抽象开关）；产品专属适配全部留在 `setCfgBuilderOptions()` 或单项目蓝图 `save(path)`。

### 坑 10：凭据与自定义请求头明文落盘
- **教训与对策**：Codex 的 `api_key` 与 `headers` 必须经单次命令环境变量（`env_key` / `env_http_headers`）透传，绝不明文写进 `config.toml`；Native 凭据走 stdin 传给独立 `python -I` 传输进程。

### 坑 11：吞掉底层报错只返模糊状态码
- **现象**：Native 基础设施报错被吞成 `"command infrastructure failed"`，OpenCode 校验失败只返回裸 `FAILED_CONTEXT_VERIFY`，导致 20 分钟长任务失败后完全无法定位根因。
- **教训与对策**：`Status` 已升级为可带 `.desc` 的不可变 `int` 值对象，所有复杂报错路径一律通过 `Status.XXX("stage=...; <原文错误>")` 直接透传，不做多余脱敏也不吞异常。

### 坑 12：多模态附件约束与错误归类
- **教训与对策**：不同 CLI 对附件的协议限制不同（如 Codex 要求图片必须在文本前且不支持 PDF，OpenCode 需核对模型目录模态支持）；不支持图片/PDF 时必须明确返回 `Status.UNSUPPORTED_IMAGE` / `Status.UNSUPPORTED_PDF`，不得混成普通 `FAILED`。
