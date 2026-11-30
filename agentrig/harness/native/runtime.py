"""Native product factory and non-streaming model/tool loop."""

import json
import math
import os
import platform
import ssl
import sys
import sysconfig
from decimal import Decimal
from pathlib import Path

from ..base import Harness, HarnessFactory
from ...utils.config import ApiFormat
from ...utils.context import ToolStatus
from ...utils.result import AgentResultStatus
from .model import NativeProtocol, NativeProtocolError
from .serializer import NativeContext, NativeSerializer
from .tools import NativeTools


class NativeHarnessFactory(HarnessFactory):
    name = "native"

    @classmethod
    def default(cls, builder):
        builder.harness.name(cls.name)
        builder.harness.options({"requestTimeout": 60, "allowedTools": []})

    @classmethod
    def validate(cls, builder):
        """Require a selected model and its openai-compatible provider.

        The provider must have a gateway and API key. The current Python
        interpreter must be executable and transport.py readable. Options are
        requestTimeout (finite positive seconds, default 60) and allowedTools
        (an array containing only run_command, default empty).
        A selected model.effect must be nonblank and is sent as the
        OpenAI-compatible reasoning_effort request field.
        """
        model = builder.model()
        options = builder.harness.options()
        supplied = ["harness.name", "harness.options"]
        missing, invalid = [], []
        if model is None:
            missing.append("model")
        else:
            supplied.append("model")
            provider = builder.provider.providers().get(model.provider)
            if provider is None:
                missing.append("provider_config[model.provider]")
            else:
                supplied.extend(("provider.api_format", "provider.gateway", "provider.api_key"))
                if provider.api_format != ApiFormat.OPENAI_COMPATIBLE:
                    invalid.append("provider.api_format")
            if model.api_format != ApiFormat.OPENAI_COMPATIBLE:
                invalid.append("model.api_format")
            if model.effect is not None and not model.effect.strip():
                invalid.append("model.effect")
        executable = Path(sys.executable)
        if executable.is_file() and os.access(executable, os.X_OK):
            supplied.append("sys.executable")
        else:
            missing.append("sys.executable")
        transport = Path(__file__).with_name("transport.py")
        if transport.is_file() and os.access(transport, os.R_OK):
            supplied.append("transport.py")
        else:
            missing.append("transport.py")
        invalid.extend("harness.options." + key for key in sorted(set(options) - {"requestTimeout", "allowedTools"}))
        timeout = options.get("requestTimeout", 60)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            invalid.append("harness.options.requestTimeout")
        tools = options.get("allowedTools", [])
        if not isinstance(tools, (list, tuple)) or any(not isinstance(tool, str) or tool not in NativeTools.KNOWN_TOOLS for tool in tools):
            invalid.append("harness.options.allowedTools")
        if missing or invalid:
            raise ValueError(f"Native configuration: supplied={supplied}; missing={missing}; invalid={invalid}")

    @classmethod
    def getProvidedModelList(cls):
        return ()

    @classmethod
    def getHarnessOptions(cls):
        return {"allowedTools": ["run_command"]}

    @classmethod
    def getRequiredPaths(cls, env_vals):
        executable = Path(sys.executable)
        candidates = [executable, executable.resolve(), Path(__file__).with_name("transport.py")]
        for name in ("stdlib", "platstdlib", "purelib", "platlib"):
            value = sysconfig.get_path(name)
            if value:
                candidates.append(Path(value))
        for name in ("LIBDIR", "LIBPL"):
            value = sysconfig.get_config_var(name)
            if isinstance(value, str) and value:
                candidates.append(Path(value))
        multiarch = sysconfig.get_config_var("MULTIARCH")
        if isinstance(multiarch, str) and multiarch:
            candidates.append(Path("/lib") / multiarch)
        loader = {"x86_64": "ld-linux-x86-64.so.2", "aarch64": "ld-linux-aarch64.so.1",
                  "armv7l": "ld-linux-armhf.so.3", "i686": "ld-linux.so.2",
                  "ppc64le": "ld64.so.2", "s390x": "ld64.so.2",
                  "riscv64": "ld-linux-riscv64-lp64d.so.1"}.get(platform.machine())
        if loader:
            candidates.extend((Path("/lib64") / loader, Path("/lib") / loader))
            if isinstance(multiarch, str) and multiarch:
                candidates.append(Path("/lib") / multiarch / loader)
        verify = ssl.get_default_verify_paths()
        candidates.extend(Path(value) for value in (verify.cafile, verify.capath,
                          "/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/gai.conf") if value)
        result = []
        for path in candidates:
            if path.exists() and (path, False) not in result:
                result.append((path, False))
        return tuple(result)

    @classmethod
    def createHarness(cls, config):
        return NativeHarness(config, NativeSerializer())


class NativeHarness(Harness):
    """Run a model conversation through the caller's resident Execution."""

    def _run(self, execution, context, result, on_turn=None):
        if not isinstance(context, NativeContext):
            raise TypeError("NativeHarness requires NativeContext")
        model = self._cfg.model()
        provider = self._cfg.provider_config.require(model.provider)
        options = self._cfg.harness.options
        timeout = options.get("requestTimeout", 60)
        allowed = tuple(options.get("allowedTools", ()))
        tools = NativeTools.definitions(allowed)
        pending = []
        try:
            while True:
                payload = {"url": provider.gateway.rstrip("/") + "/chat/completions",
                           "apiKey": provider.api_key, "model": model.name,
                           "messages": context.messages, "tools": tools, "requestTimeout": timeout}
                if model.effect is not None:
                    payload["reasoning_effort"] = model.effect
                process = execution.execute([sys.executable, "-I", str(Path(__file__).with_name("transport.py"))],
                                            stdin=json.dumps(payload, ensure_ascii=False), timeout=timeout)
                if process.status == "cancelled":
                    result.markCancelled()
                    return result
                if process.status == "timed_out":
                    result.markFailed(f"Model HTTP request timed out after {Decimal(str(timeout)):f} seconds")
                    return result
                if process.status == "failed":
                    result.markFailed("Model HTTP worker failed")
                    return result
                if process.returncode != 0:
                    result.markFailed(f"Model HTTP worker exited with code {process.returncode}")
                    return result
                response = None
                try:
                    response = NativeProtocol.parseStrictJson(process.stdout)
                    if not isinstance(response, dict) or type(response.get("ok")) is not bool:
                        raise ValueError("invalid worker response")
                    if not response["ok"]:
                        worker_error = response.get("error")
                        if not isinstance(worker_error, str) or not worker_error:
                            raise ValueError("invalid worker error")
                        result.markFailed(
                            f"Model HTTP request failed: {worker_error}",
                        )
                        return result
                except (ValueError, RuntimeError) as error:
                    result.markFailed(f"Model response failed: {error}")
                    return result
                try:
                    reply = NativeProtocol.parseCompletion(response.get("body"))
                except NativeProtocolError as error:
                    message = NativeProtocol.partialAssistantMessage(response.get("body"))
                    if message is not None:
                        context.messages.append(message)
                        if on_turn is not None:
                            for turn in self.serializer.deserialize(context):
                                on_turn(turn)
                        if message.get("content"):
                            result.appendText(message["content"])
                    result.markFailed(f"Model response failed: {error}")
                    return result
                pending = list(reply.tool_calls)
                assistant = {"role": "assistant", "content": reply.content or None}
                if pending:
                    assistant["tool_calls"] = [{"id": call.id, "type": "function", "function": {"name": call.name, "arguments": call.arguments}} for call in pending]
                if reply.reasoning is not None:
                    assistant["reasoning_content"] = reply.reasoning
                context.messages.append(assistant)
                if on_turn is not None:
                    for turn in self.serializer.deserialize(context):
                        on_turn(turn)
                if reply.content:
                    result.appendText(reply.content)
                if not reply.tool_calls:
                    result.markSucceeded()
                    return result
                while pending:
                    call = pending[0]
                    if call.name != "run_command" or call.name not in allowed:
                        status, error = ToolStatus.REJECTED, "tool is not allowed"
                        response = {"status": "rejected", "error": error}
                    else:
                        try:
                            values = NativeTools.validateRunCommand(call.arguments)
                        except ValueError as exc:
                            status, error = ToolStatus.REJECTED, f"invalid arguments: {exc}"
                            response = {"status": "rejected", "error": error}
                        else:
                            command = execution.execute(values["argv"], stdin=values["input"])
                            if command.status == "exited":
                                status, error = ToolStatus.SUCCEEDED, None
                                response = {"returncode": command.returncode, "stdout": command.stdout, "stderr": command.stderr}
                            elif command.status == "cancelled":
                                status, error = ToolStatus.CANCELLED, "command cancelled"
                                response = {"status": "cancelled", "error": error, "returncode": command.returncode, "stdout": command.stdout, "stderr": command.stderr}
                            else:
                                status, error = ToolStatus.FAILED, "command infrastructure failed"
                                response = {"status": "failed", "error": error, "returncode": command.returncode, "stdout": command.stdout, "stderr": command.stderr}
                    context.messages.append({"role": "tool", "tool_call_id": call.id,
                                             "content": json.dumps(response, ensure_ascii=False)})
                    pending.pop(0)
                    if on_turn is not None:
                        for turn in self.serializer.deserialize(context):
                            on_turn(turn)
                    if status == ToolStatus.CANCELLED:
                        result.markCancelled()
                        return result
                    if status == ToolStatus.FAILED:
                        result.markFailed(error)
                        return result
        finally:
            for call in pending:
                cancelled = result.status == AgentResultStatus.CANCELLED
                status = ToolStatus.CANCELLED if cancelled else ToolStatus.REJECTED
                error = "run ended before tool execution"
                context.messages.append({"role": "tool", "tool_call_id": call.id,
                                         "content": json.dumps({"status": status.value, "error": error})})
                if on_turn is not None:
                    for turn in self.serializer.deserialize(context):
                        on_turn(turn)
