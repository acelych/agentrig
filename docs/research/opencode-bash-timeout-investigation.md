# OpenCode Bash timeout：增量取消调查与验证

> 历史来源说明：本文按提取时原文保留，其中的 KPLibrarian 场景和原仓示例链接仅说明调查来源，不属于 AgentRig 当前公共契约。

## 1. 目标与结论

验收目标：只取消模型调用 Bash 时的执行 deadline，其余原生行为保持不变。

本机 `opencode --version` 为 **1.19.4**。该版本可以用 `tool.execute.before` hook 增量实现目标，**无需注册同名工具、复制 Bash 实现、修改 KPLibrarian 业务或重编译 OpenCode**。

插件见原 OpenLibr 仓库 `examples/opencode-no-timeout.js`。执行前仅将 `bash` 的 `args.timeout` 设为 `2 ** 31`；命令、工作目录及其他参数不改，其他工具不改。

这不是把 deadline 延长到约 24.9 天：该版本使用的 Effect Clock 对超过 `2 ** 31 - 1` 毫秒的 sleep **不调用 `setTimeout`，也不调度恢复回调**。因此原生 Bash 的 timeout 分支一直挂起，退出与取消两个分支仍照常竞争。

这是经过源码和运行验证的**版本相关实现行为**，不是 OpenCode 官方承诺的关闭开关。结论限定于 OpenCode V1 1.19.4 / Effect 4.0.0-beta.83；升级后应重新核验，不能直接外推到 V2 或其他时钟实现。

## 2. 精确版本与实际执行链

调查日期：2026-10-31。

- npm 安装包 `opencode-ai` 及本机可执行文件均报告 1.19.4。
- 官方 tag `v1.19.4` 指向提交 `148842ef7cb1bc34192b3fff57d0f9721ab9c801`。
- 同一 tag 同时存在 V1 与 V2 实现；本次 `opencode run` 的实际行为通过本机 CLI 验证，不能用 V2 的 `packages/core/src/tool/bash.ts` 替代 V1 证据。
- V1 暴露的工具名和权限键仍是 `bash`，具体实现已迁到 `packages/opencode/src/tool/shell.ts`，不是旧路径 `tool/bash.ts`。

实际调用顺序：

1. `SessionTools.resolve` 创建工具调用上下文。
2. 触发 `tool.execute.before`，传递原参数对象。
3. 调用原 `item.execute(args, ctx)`。
4. `Tool.wrap` 再次按原参数 schema 解码，随后进入原 ShellTool。
5. 原实现解析命令、检查权限、解析目录、合并 `shell.env`、启动进程和处理输出。
6. `Effect.raceAll` 竞争进程结束、用户取消和 timeout。
7. 原结果继续经 `tool.execute.after` 与原会话处理路径返回。

官方源码：

- [tag 与提交](https://github.com/anomalyco/opencode/tree/148842ef7cb1bc34192b3fff57d0f9721ab9c801)
- [V1 session/tools.ts](https://github.com/anomalyco/opencode/blob/v1.19.4/packages/opencode/src/session/tools.ts)
- [V1 tool/tool.ts](https://github.com/anomalyco/opencode/blob/v1.19.4/packages/opencode/src/tool/tool.ts)
- [V1 tool/shell.ts](https://github.com/anomalyco/opencode/blob/v1.19.4/packages/opencode/src/tool/shell.ts)
- [V1 tool/shell/id.ts](https://github.com/anomalyco/opencode/blob/v1.19.4/packages/opencode/src/tool/shell/id.ts)

## 3. 为什么该参数值能够真正停止计时

### 3.1 参数仍通过原校验

V1 `ShellPrompt.parameterSchema()` 使用可选的 `PositiveInt`。该类型为 `Schema.Int.check(Schema.isGreaterThan(0))`，没有 V2 Bash 的十分钟上限。`2147483648` 是合法整数，能够通过原解码器。

`0` 不合法；仅删除参数则回到默认时间。把模型侧 schema 改成允许 `0` 也不够，因为原 `Tool.wrap` 还会执行原 schema 校验。

依据：

- [V1 shell/prompt.ts](https://github.com/anomalyco/opencode/blob/v1.19.4/packages/opencode/src/tool/shell/prompt.ts)
- [PositiveInt 定义](https://github.com/anomalyco/opencode/blob/v1.19.4/packages/schema/src/schema.ts)

### 3.2 原 timeout 分支使用 Effect Clock

原 ShellTool 使用：

```typescript
const timeout = Effect.sleep(`${input.timeout + 100} millis`)
```

当 `input.timeout = 2147483648` 时，sleep 是 `2147483748 millis`。Effect 4.0.0-beta.83 的 `ClockImpl.sleep` 包含：

```typescript
const MAX_TIMER_MILLIS = 2 ** 31 - 1
// callback registration:
if (millis > MAX_TIMER_MILLIS) return
const handle = setTimeout(() => resume(void_), millis)
```

超过上限时，注册函数直接返回，sleep 保持挂起，没有倒计时。这里也不会触发 Node/Bun 对超大 `setTimeout` 的溢出处理，因为根本没有调用它。

本次使用真实 Effect 包捕获定时器注册验证：普通 sleep 注册一个定时器；上述 sleep 注册 **零个**定时器，保持 pending，且仍可中断。

版本依据：

- [OpenCode 的 Effect 版本](https://github.com/anomalyco/opencode/blob/v1.19.4/package.json)
- [Effect 4.0.0-beta.83 Clock 实现](https://unpkg.com/effect@4.0.0-beta.83/src/internal/effect.ts)
- [该版本 OpenCode 对 Effect 的补丁](https://github.com/anomalyco/opencode/blob/v1.19.4/patches/effect%404.0.0-beta.83.patch)：只修改 HTTP API schema，不修改 Clock。

## 4. 保持原实现的行为核对

插件不注册 `tool`，不修改全局计时器，也不替换子进程函数。以下路径继续由原生实现负责：

| 行为 | 保留方式与证据 |
| --- | --- |
| 命令及参数校验 | 原 `Tool.wrap`；hook 只写 `args.timeout` |
| Bash / PowerShell / cmd 的 shell 选择 | 原 `Shell.acceptable` 与 `cmd` 分支；本次只实测 Linux Bash |
| tree-sitter 命令与路径解析 | 原 `parse`、`collect`、`BashArity.prefix` |
| Bash 与 external_directory 权限 | 原 `ask`；实际拒绝用例通过 |
| workdir、路径转换 | 原 `resolvePath`；显式 workdir 实测通过 |
| 环境继承与其他插件 | 原 `shellEnv`；与另一个 `shell.env` hook 组合实测通过 |
| stdout / stderr / UTF-8 | 原合并流；中文及 stderr 实测通过 |
| 实时 metadata | 原 `ctx.metadata`，未改写 |
| 尾部截断、完整输出落盘 | 原 `run` 与 Truncate；大输出实测通过 |
| 退出码与错误 | 原 handle 与结果封装；退出码 7 实测保留 |
| 用户取消、进程组清理 | 原 abort 分支与 CrossSpawnSpawner；原生 HTTP abort 后命令和子进程均停止 |
| 执行前后其他 hook、会话存储 | 原 SessionTools 路径；插件没有重新实现 |
| 其他工具与网络等有界操作 | hook 仅匹配工具名 `bash`；不修改其他工具或全局 Clock |

原生取消的清理阶段仍可使用三秒强制终止升级；这是进程回收操作，不是命令的总执行 deadline。

## 5. 实测范围与证据

临时验证环境全部位于被忽略的 `.agents/opencode-timeout-audit/`，不使用真实认证。验证包括：

### 单元边界

命令：`node verify-clock.mjs`，在上述目录执行。

已通过：只修改 Bash timeout、其他参数保持相等、不改变其他工具参数、原 PositiveInt 接受值、真实 Effect Clock 不注册该 deadline 的计时器、pending sleep 仍可中断。

### 原生 CLI 集成边界

通过本机真实 `opencode run`、真实插件加载和原生 Bash 执行，用本地确定性 OpenAI-compatible HTTP 服务发出工具调用。本地服务是模型替身，**不是实际模型业务验收**。

累计通过九项，已通过项目未因交接或文案调整重复运行：

1. 无插件、`timeout=1`：约 101 毫秒后的原生超时分支终止命令。
2. 有插件、同一短 timeout：约 400 毫秒的命令完成，输出包含完成标记。
3. 有插件、不传 timeout：不会回落到测试设置的 1 毫秒默认值。
4. 中文 stdout、stderr 和退出码 7 保留。
5. 显式 Bash 命令拒绝规则仍拒绝执行。
6. `/usr` 作为外部 workdir 的拒绝规则仍拒绝执行。
7. 大输出仍截断、保留尾部标记并写出完整输出文件。
8. 显式 workdir 与另一个插件的 `shell.env` 生效。
9. 原生 `opencode serve` + CLI attach：工具持续运行超过短 deadline 后，通过 `/session/{id}/abort` 取消；命令及其子进程停止，工具不再是 pending/running，CLI 收到原生 `MessageAbortedError`。

运行命令分批为：

```text
python verify-native.py
python verify-native.py exit-and-unicode permission-deny external-deny large-output
python verify-native.py external-deny large-output
python verify-native.py workdir-and-env cancel
python verify-native.py cancel
```

调查中修正了测试设施问题：一次独立配置初始化超过验证脚本的 40 秒上限；初版夹具继承了父进程 PWD，后续显式设定 PWD/目录；取消验证改用真实 serve/attach，并按原生取消事件核对，未将未完成的测试计为通过。失败阶段遗留的本次测试子进程已明确终止。未修改 OpenCode 原实现来迁就夹具。

每例的 CLI 事件、provider 工具回执位于 `native/<case>/`；取消现场另有 `cancelled-messages.json`。没有执行 KPLibrarian 全量测试，也没有重新运行知识库真实模型闭环。

## 6. 现有方案与其他扩展点

本次 npm/GitHub 定向检索没有找到已经确认按此机制只关闭 Bash timeout 的现成插件；这不是证明整个生态不存在。

- `opencode-auto-resume` / `opencode-timeout-handler` 处理的是模型或服务出错后的恢复，不等于取消 Bash deadline。
- [opencode-pty](https://github.com/shekohex/opencode-pty) 提供独立 PTY 生命周期和工具；其 README 明确记录权限 ask 的差异，不符合本次只取消 timeout、其余不动的目标。
- 仅修改环境默认值或执行前删除 timeout，仍会计时。
- `tool.definition` 只改变模型侧工具定义，没有原 execute 装饰入口，不能单靠它取消原解码和计时。
- SDK 的公开工具列表不是原生工具 execute 函数，不能把重新调用会话工具当作原函数装饰器。
- 当前方案使用已经存在的参数 hook，并保留原工具，故不需要进入完整覆盖路线。

## 7. 安装与生效

已将与示例、验证原型相同的插件安装到：

```text
~/.config/opencode/plugins/opencode-no-timeout.js
```

OpenCode 会自动发现该目录，无需修改现有 `opencode.json`、认证或模型配置。**退出并重启 OpenCode 后生效；运行中的会话不会热加载。**

插件需要存在于实际执行长命令的那层 OpenCode 中。外层 Bash 等待 KPLibrarian 时，外层必须加载它；独立配置目录、沙箱或使用 `--pure` 的进程不能默认视为已加载。

安装效果为：所有经该 hook 的 Bash 调用都不再使用模型给出的 timeout 或默认 timeout；原参数定义和描述保留。该行为来自已安装插件，不代表原生默认值已经改变。其他插件若随后再次改写 timeout，也需要按实际加载次序核对。

撤销时移除此单个插件并重启即可。若升级 OpenCode/Effect，须重新核验参数 schema、hook 顺序、Clock 上限处理、取消与进程回收，不能仅以“短命令能运行”宣布兼容。
