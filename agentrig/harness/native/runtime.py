"""Native product factory and non-streaming model/tool loop."""

import json
import math
import os
import re
import sys
import sysconfig
from copy import deepcopy
from importlib.resources import files
from pathlib import Path

from ..base import Harness, HarnessFactory
from ...utils.config import ApiFormat
from ...utils.misc import Json, Status
from .serializer import NativeContext, NativeSerializer


class NativeHarnessFactory(HarnessFactory):
    name = "native"

    @classmethod
    def setCfgBuilderOptions(cls, cfg_builder, default: bool = False) -> None:
        if default:
            cfg_builder.harness.options({"requestTimeout": 60, "allowedTools": []})

    @classmethod
    def canCfgBuilderWorks(cls, builder):
        """Require a selected model and its openai-compatible provider.

        The provider must have a gateway and API key. The current Python
        interpreter must be executable and transport.py readable. Options are
        requestTimeout (finite positive seconds, default 60) and allowedTools
        (an array containing only run_command, default empty).
        A selected model.effort must be nonblank and is sent as the
        OpenAI-compatible reasoning_effort request field.
        """
        model = builder.provider.model()
        provider = builder.provider.provider()
        options = builder.harness.options()
        supplied = ["harness.name", "harness.options"]
        missing, invalid = [], []
        if provider is None:
            missing.append("provider_config")
        else:
            supplied.extend(("provider.api_format", "provider.gateway", "provider.api_key"))
            if provider.api_format != ApiFormat.OPENAI_COMPATIBLE:
                invalid.append("provider.api_format")
        if model is None:
            missing.append("model")
        else:
            supplied.append("model")
            if provider is not None and provider.name != model.provider:
                invalid.append("model.provider")
            if model.api_format != ApiFormat.OPENAI_COMPATIBLE:
                invalid.append("model.api_format")
            if model.effort is not None and not model.effort.strip():
                invalid.append("model.effort")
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
        if not isinstance(tools, (list, tuple)) or any(not isinstance(tool, str) or tool not in NativeHarness.KNOWN_TOOLS for tool in tools):
            invalid.append("harness.options.allowedTools")
        elif "allowedTools" in options:
            allow_commands = builder.harness.allow_commands()
            if allow_commands is True and NativeHarness.RUN_COMMAND not in tools:
                invalid.append("harness.allow_commands")
            elif allow_commands is False and NativeHarness.RUN_COMMAND in tools:
                invalid.append("harness.allow_commands")
        if builder.harness.auto_compact() is True:
            invalid.append("harness.auto_compact")
        if builder.harness.allow_web() is True:
            invalid.append("harness.allow_web")
        if builder.harness.allow_subagents() is True:
            invalid.append("harness.allow_subagents")
        if missing or invalid:
            raise ValueError(f"Native configuration: supplied={supplied}; missing={missing}; invalid={invalid}")

    @classmethod
    def getProvidedModelList(cls):
        return ()

    @classmethod
    def getRequiredPaths(cls, env_vals, home_cache):
        executable = Path(sys.executable)
        candidates = [Path(__file__).with_name("transport.py")]
        for name in ("stdlib", "platstdlib", "purelib", "platlib"):
            value = sysconfig.get_path(name)
            if value:
                candidates.append(Path(value))
        for name in ("LIBDIR", "LIBPL"):
            value = sysconfig.get_config_var(name)
            if isinstance(value, str) and value:
                candidates.append(Path(value))
        result = dict.fromkeys(cls.getPosixRuntimePaths(executable))
        for path in candidates:
            if path.exists():
                for actual in (path, path.resolve()):
                    result[actual] = None
        return tuple((path, False) for path in result)

    @classmethod
    def getHarness(cls, config):
        return NativeHarness(config, NativeSerializer())


class NativeHarness(Harness):
    """Run a model conversation through the caller's resident Execution."""

    RUN_COMMAND = "run_command"
    KNOWN_TOOLS = (RUN_COMMAND,)
    DEFINITIONS = {
        RUN_COMMAND: {
            "type": "function",
            "function": {
                "name": RUN_COMMAND,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                        "input": {"type": "string"},
                    },
                    "required": ["argv"],
                    "additionalProperties": False,
                },
            },
        },
    }

    @classmethod
    def definitions(cls, allowed):
        if cls.RUN_COMMAND not in allowed:
            return []
        description = files("agentrig").joinpath(
            "prompts", "native-run-command.md",
        ).read_text(encoding="utf-8").strip()
        definition = deepcopy(cls.DEFINITIONS[cls.RUN_COMMAND])
        definition["function"]["description"] = description
        return [definition]

    def run(self, execution, hctx, emit) -> Status:
        if not isinstance(hctx, NativeContext):
            raise TypeError("NativeHarness requires NativeContext")
        model = self.cfg.provider.model
        provider = self.cfg.provider.spec
        options = self.cfg.harness.options
        timeout = options.get("requestTimeout", 60)
        if "allowedTools" in options:
            allowed = tuple(options["allowedTools"])
        else:
            allowed = (self.RUN_COMMAND,) if self.cfg.harness.allow_commands is True else ()
        tools = self.definitions(allowed)

        while True:
            payload = {"url": provider.gateway.rstrip("/") + "/chat/completions",
                       "apiKey": provider.api_key, "model": model.name,
                       "messages": [{key: value for key, value in message.items() if not key.startswith("_")}
                                    for message in hctx.messages],
                       "tools": tools, "requestTimeout": timeout}
            if provider.headers:
                payload["headers"] = dict(provider.headers)
            if model.effort is not None:
                payload["reasoning_effort"] = model.effort
            process = execution.execute([sys.executable, "-I", str(Path(__file__).with_name("transport.py"))],
                                        stdin=json.dumps(payload, ensure_ascii=False), timeout=timeout)
            if process.status is not Status.SUCCEEDED:
                return process.status
            try:
                if not isinstance(process.stdout, str):
                    raise ValueError("invalid worker response")
                response = Json.loads(process.stdout)
                if not isinstance(response, dict) or type(response.get("ok")) is not bool:
                    raise ValueError("invalid worker response")
                if not response["ok"]:
                    http_status = response.get("http_status")
                    if (not isinstance(response.get("error"), str) or not response["error"]
                            or http_status not in (400, 413, 415, 422)
                            or not isinstance(response.get("body"), str)):
                        return Status.FAILED
                    body = Json.loads(response["body"])
                    error = body.get("error") if isinstance(body, dict) else None
                    if not isinstance(error, dict):
                        return Status.FAILED
                    code, reason = error.get("code"), error.get("message")
                    if http_status in (400, 413) and (
                        (isinstance(code, str) and code.strip().lower() in (
                            "context_length_exceeded", "context_window_exceeded",
                        ))
                        or (isinstance(reason, str) and any(marker in reason.lower() for marker in (
                            "context_length_exceeded",
                            "context_window_exceeded",
                            "maximum context length",
                            "context length exceeded",
                            "context window exceeded",
                            "exceeds the context window",
                            "exceeds the maximum context",
                        )))
                    ):
                        return Status.FAILED_CONTEXT_OVERFLOW
                    if http_status not in (400, 415, 422):
                        return Status.FAILED
                    rejected = {}
                    if code in ("unsupported_image", "image_not_supported"):
                        rejected["image_url"] = Status.UNSUPPORTED_IMAGE
                    elif code in ("unsupported_pdf", "pdf_not_supported"):
                        rejected["file"] = Status.UNSUPPORTED_PDF
                    elif isinstance(reason, str):
                        for modality, kind, status in (("image", "image_url", Status.UNSUPPORTED_IMAGE),
                                                       ("pdf", "file", Status.UNSUPPORTED_PDF)):
                            if re.search(rf"\b(?:model|endpoint) does not support {modality} (?:inputs?|attachments?)\b",
                                         reason, re.IGNORECASE):
                                rejected[kind] = status
                    if rejected:
                        for message in payload["messages"]:
                            content = message.get("content")
                            if message.get("role") == "user" and isinstance(content, list):
                                for part in content:
                                    if part["type"] in rejected:
                                        return rejected[part["type"]]
                    return Status.FAILED
                body = response.get("body")
                if isinstance(body, str):
                    body = Json.loads(body)
                elif not isinstance(body, dict):
                    raise ValueError("invalid worker body")
                usage = body.get("usage")
                if isinstance(usage, dict):
                    total = usage.get("total_tokens")
                    if type(total) is int and total >= 0:
                        hctx.token_usage = total
                    else:
                        inp = usage.get("input_tokens")
                        out = usage.get("output_tokens")
                        if type(inp) is int and inp >= 0 and type(out) is int and out >= 0:
                            hctx.token_usage = inp + out
                        else:
                            prompt_t = usage.get("prompt_tokens")
                            comp_t = usage.get("completion_tokens")
                            if type(prompt_t) is int and prompt_t >= 0 and type(comp_t) is int and comp_t >= 0:
                                hctx.token_usage = prompt_t + comp_t
            except (ValueError, RuntimeError):
                return Status.FAILED
            try:
                reply = self.serializer.parseCompletion(body)
            except ValueError:
                message = self.serializer.partialAssistantMessage(body)
                if message is not None:
                    emit(NativeContext([message]))
                return Status.FAILED
            calls = reply["tool_calls"]
            assistant = {"role": "assistant", "content": reply["content"] or None}
            if reply["reasoning"] is not None:
                assistant["reasoning_content"] = reply["reasoning"]
            if not calls:
                emit(NativeContext([assistant]))
                return Status.SUCCEEDED

            wire_calls = [
                {"id": call["id"], "type": "function",
                 "function": {"name": call["name"], "arguments": call["arguments"]}}
                for call in calls
            ]
            hctx.messages.append({**assistant, "tool_calls": wire_calls})
            # Text is independently verifiable. Deliver each tool request only with its reply.
            if assistant["content"] is not None or "reasoning_content" in assistant:
                emit(NativeContext([assistant]))
            for call, wire_call in zip(calls, wire_calls):
                fatal_status = None
                if call["name"] not in self.KNOWN_TOOLS:
                    status, error = Status.UNSUPPORTED, "unknown tool"
                    response = {}
                elif call["name"] not in allowed:
                    status, error = Status.REJECTED, "tool is not allowed"
                    response = {}
                else:
                    try:
                        values = self.serializer.validateRunCommand(call["arguments"])
                    except ValueError as exc:
                        status, error = Status.FAILED, f"invalid arguments: {exc}"
                        response = {}
                    else:
                        command = execution.execute(values["argv"], stdin=values["input"])
                        status, error = command.status, None
                        response = {"returncode": command.returncode, "stdout": command.stdout, "stderr": command.stderr}
                        if status.base() is Status.CANCELLED:
                            error = "command cancelled"
                        elif status.base() is Status.REJECTED:
                            error = "command rejected by execution policy"
                        elif status.base() is Status.TIMEOUT:
                            fatal_status, error = status, "command timed out"
                        elif status.base() is Status.FAILED and command.error is not None:
                            fatal_status, error = status, "command infrastructure failed"
                if status is not Status.SUCCEEDED:
                    response.update(status=status.name.lower(), error=error)
                message = {"role": "tool", "tool_call_id": call["id"],
                           "content": json.dumps(response, ensure_ascii=False)}
                hctx.messages.append(message)
                emit(NativeContext([
                    {"role": "assistant", "content": None, "tool_calls": [wire_call]}, message,
                ]))
                if status.base() is Status.CANCELLED:
                    return status
                if fatal_status is not None:
                    return fatal_status
