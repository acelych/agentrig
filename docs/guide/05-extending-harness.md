# 05. 接入新的 Harness 产品

> 完整基类签名与内置产品细节见手册：[05. Harness 扩展契约与内置产品](reference/05-harness-contracts.md)。

AgentRig 没有全局插件注册表，也不扫描第三方入口点。如果要把一个新的执行后端接入进来，只需要做两件事：在 `agentrig/harness/` 下实现四个配套类，然后把工厂类显式加入 `agentrig.harness.__all__`。

构建配置时，`AgentConfigBuilder.build()` 只看 `agentrig.harness.__all__`，按 `Factory.name` 精确匹配唯一实现。找不到或出现重名，直接报错。

---

## 一个产品需要实现的四个类

| 角色 | 基类 | 职责 |
| --- | --- | --- |
| 工厂 | `HarnessFactory` | 全类方法，无实例状态。负责校验配置、导入本机默认、声明沙箱路径、创建 `Harness` |
| 原生上下文 | `HarnessContext` | 产品完整内容或由 Harness 选取的增量片段 |
| 序列化器 | `HarnessSerializer` | 无状态。负责把 `AgentContext` 转成产品原生格式，以及把产品输出还原为标准 `TurnContext` |
| 执行器 | `Harness` | 随 `Agent` 存活。只需覆写 `_run`，借传入的 `Execution` 执行命令并更新 `AgentResult` |

---

## 最小实现骨架

下面这段代码展示了接入一个名为 `acme` 的新产品所需的全部方法签名：

```python
from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

from agentrig import AgentContext, Answer, Prompt, Status
from agentrig.harness import (
    Harness,
    HarnessContext,
    HarnessFactory,
    HarnessSerializer,
    RequiredPath,
)


class AcmeContext(HarnessContext):
    def __init__(self, messages: list[dict]):
        self.messages = messages


class AcmeSerializer(HarnessSerializer):
    def serialize(self, context, workspace: Path) -> AcmeContext:
        # 示例产品只支持系统文本、纯文本请求和回答。
        persist = context.persist
        if persist.instructions or persist.tools or persist.skills:
            raise NotImplementedError("Acme cannot represent these declarations")
        messages = []
        if persist.system is not None:
            messages.append({"role": "system", "content": persist.system})
        for turn in context.turns:
            if isinstance(turn, Prompt) and not turn.files and not turn.skills:
                role = "user"
            elif isinstance(turn, Answer):
                role = "assistant"
            else:
                raise NotImplementedError("Acme supports text conversations only")
            messages.append({"role": role, "content": turn.content})
        return AcmeContext(messages)

    def deserialize(self, actx, hctx: AcmeContext):
        if not isinstance(hctx, AcmeContext):
            raise TypeError("source must be AcmeContext")
        turns = [Answer(m["content"]) for m in hctx.messages]
        actx.turns.extend(turns)
        return None, turns or None

    def tokenUsage(self, context: AcmeContext, unit: str) -> int | None:
        # 拿不到准确计数时返回 None，不要用字符数估算
        return None


class AcmeHarness(Harness):
    def _run(self, execution, actx: AgentContext, hctx: AcmeContext, result, on_turn=None):
        # 示例协议：通过 stdin 发送已投影的消息列表。
        probe = execution.execute(["acme", "run"], stdin=json.dumps(hctx.messages))
        if probe.status is not Status.SUCCEEDED:
            return probe.status
        # 示例协议：最后一行必须是独立的完成标记。
        content, _, finish = probe.stdout.rstrip("\n").rpartition("\n")
        if finish != "ACME_DONE" or not content.strip():
            return Status.FAILED
        reply = AcmeContext([{"role": "assistant", "content": content}])
        _, turns = self.serializer.deserialize(actx, reply)
        for turn in turns or ():
            if on_turn is not None:
                on_turn(turn)
        return Status.SUCCEEDED


class AcmeHarnessFactory(HarnessFactory):
    name = "acme"

    @classmethod
    def validate(cls, builder) -> None:
        # 报错信息只报告字段名（缺失或非法），不要把 api_key 等字段值打印出来
        ...

    @classmethod
    def default(cls, builder) -> None:
        # 读取本机默认配置并设定自身名称；严禁修改 builder.env 下的任何字段
        builder.harness.name(cls.name)
        builder.harness.options({"permissions": "deny"})

    @classmethod
    def getProvidedModelList(cls):
        return ()

    @classmethod
    def getHarnessOptions(cls):
        return None

    @classmethod
    def getRequiredPaths(cls, env_vals, home_cache: Path) -> tuple[RequiredPath, ...]:
        # 只在 sandbox 模式下由 build() 调用；复用基类收集动态库、DNS 和证书路径
        executable = Path("/usr/local/bin/acme")
        private_cache = Path(home_cache).absolute() / "acme" / f"agent-{uuid4().hex}"
        return (
            *cls.getPosixRuntimePaths(executable),
            RequiredPath(private_cache, writable=True, owned=True),
        )

    @classmethod
    def createHarness(cls, config):
        return AcmeHarness(config, AcmeSerializer())
```

写完这四个类之后，还有两步收尾工作：

1. 在 `agentrig/harness/__init__.py` 中导入并把 `"AcmeHarnessFactory"` 放进 `__all__`。
2. 同步更新 [docs/mmds/agent-class-model.mmd](../mmds/agent-class-model.mmd)。测试套件里的 `tests/test_class_model_parity.py` 会逐类核对源码与类图是否一致。

---

## 接入时必须守住的五条边界

1. **只覆写 `_run`，不要覆写公开的 `Harness.run`**。Agent 在运行入口校验用户上下文。Harness 基类统一处理并发锁、状态切换、调用 `serialize()` 以及把投影的 `NotImplementedError` 转为 `UNSUPPORTED`。直接调用 `deserialize` 时由调用方保证目标合法，译入只核对新片段及其与历史的衔接。
2. **选定一种反序列化节奏并保持一致**。
   - `actx` 是调用方传入的会话，末尾暂存了本轮 Prompt。`hctx` 是发给产品的投影。逐步取得响应时，每一步只把新片段交给 `deserialize(actx, fragment)`。输入由 Agent 管理，产品无需再追加或删除它。
   - 对完整导出，Harness 先核验并选取增量，排除导入的历史和已记录的输入。Serializer 不记录消费进度。回调 `on_turn` 只交付已写入的对象引用，不能再向 `actx.turns` 追加。若后段损坏，仍要通知已写入的可信前缀。
3. **私有临时目录只声明，不自建也不自删**。`getRequiredPaths` 只需返回带 `owned=True` 的 `RequiredPath`，不要在里面偷偷 `mkdir`，也不要在 `Harness.close()` 里自己 `rmtree`。创建、失败回滚与退出清理全部交给 `AgentConfigBuilder.build()` 和 `AgentConfig.close()` 统一负责。
4. **不要在 `sandbox` 配置期偷跑外部进程**。沙箱模式下，`validate()` 和 `default()` 不应直接启动目标 CLI（`default()` 仍可直接读取宿主机 `os.environ` 中的本机产品配置文件，不消费 `builder.env.env_vals()`）；版本探测等外部命令应放到 `_run` 里经由 `execution.execute(...)` 在隔离边界内执行。
5. **诚实报错，不做静默降级**。非交互模式下拒绝 `"ask"` 权限；无法把 `model.effort` 真实传给上游时在 `validate()` 拒绝；若产品支持运行期命令工具并希望配合 `CliTool` 使用，需同时覆写 `canExecuteCommands(cls, builder)` 诚实报告当前选项是否已授予命令执行权限；不要把进程退出码 `0` 当作会话成功；算不准的 `tokenUsage` 直接返回 `None`。

---

上一篇：[04. 上下文、持久化与跨产品切换](04-context.md) ｜ 下一篇：[06. 自定义 CLI 工具与结构化反馈](06-clitool.md) ｜ 查阅完整接口：[参考手册](reference/README.md)
