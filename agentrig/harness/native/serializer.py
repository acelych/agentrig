"""Native's stateless projection of caller-owned conversational history."""

import json
import shlex
from collections.abc import Mapping
from pathlib import Path

from ..serializer import HarnessContext, HarnessSerializer
from ...utils.context import (
    Answer, BashToolCall, CustomToolCall, Prompt, Reasoning, ReasoningState, ToolStatus,
)
from .model import NativeProtocol
from .tools import NativeTools


class NativeContext(HarnessContext):
    def __init__(self, messages, boundary):
        self.messages = messages
        self.boundary = boundary
        self.cursor = len(messages)


class NativeSerializer(HarnessSerializer):
    @staticmethod
    def _file(path, workspace, optional=False):
        source = path if path.is_absolute() else workspace / path
        if optional and not source.exists():
            return None
        if not source.is_file():
            raise ValueError(f"Context file is missing or not a regular file: {path}")
        return {"path": str(source), "content": source.read_text(encoding="utf-8")}

    def serialize(self, context, workspace):
        context.validate()
        if not isinstance(workspace, (str, Path)):
            raise TypeError("workspace must be str or Path")
        workspace = Path(workspace)
        system = context.persist.system
        project = context.persist.project
        files = [item for path in project.files if (item := self._file(
            path, workspace, path in (Path("AGENTS.md"), Path("CLAUDE.md")),
        )) is not None]
        skills = []
        for name, (cue, path) in system.skills.items():
            source = path if path.is_absolute() else workspace / path
            if not source.exists() or not (source.is_file() or source.is_dir()):
                raise ValueError(f"Skill path is missing or invalid: {path}")
            skills.append({"name": name, "cue": cue, "path": str(source)})
        persistent = {"meta": system.meta, "tools": system.tools, "skills": skills,
                      "project_texts": project.texts, "project_files": files}
        messages = [{"role": "system", "content": json.dumps(persistent, ensure_ascii=False)}]
        last = "system"
        for turn in context.turns:
            if isinstance(turn, Prompt):
                attachments = [item for path in turn.files if (item := self._file(path, workspace)) is not None]
                references = []
                for name in turn.skills:
                    if name not in system.skills:
                        raise ValueError(f"Unregistered skill: {name}")
                    cue, path = system.skills[name]
                    source = path if path.is_absolute() else workspace / path
                    references.append({"name": name, "cue": cue, "path": str(source)})
                content = turn.content if not attachments and not references else json.dumps({"content": turn.content, "files": attachments, "skills": references}, ensure_ascii=False)
                messages.append({"role": "user", "content": content})
                last = "user"
            elif isinstance(turn, Answer):
                if (
                    last == "assistant"
                    and messages[-1].get("content") is None
                    and "reasoning_content" in messages[-1]
                ):
                    messages[-1]["content"] = turn.content
                elif last in ("user", "tool"):
                    messages.append({"role": "assistant", "content": turn.content})
                else:
                    raise NotImplementedError("Native cannot represent this Answer order")
                last = "assistant"
            elif isinstance(turn, Reasoning):
                if (
                    turn.state != ReasoningState.FULL
                    or turn.content is None
                    or last not in ("user", "tool")
                ):
                    raise NotImplementedError(
                        "Native cannot represent this Reasoning order"
                    )
                messages.append({
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": turn.content,
                })
                last = "assistant"
            elif isinstance(turn, BashToolCall):
                if turn.workdir is not None:
                    raise NotImplementedError("Native cannot replay this tool workdir")
                try:
                    argv = shlex.split(turn.command)
                    payload = {"argv": argv, "input": turn.input} if turn.input else {"argv": argv}
                    request = NativeTools.validateRunCommand(json.dumps(payload, ensure_ascii=False))
                except ValueError as error:
                    raise NotImplementedError("Native cannot replay this command") from error
                if shlex.join(argv) != turn.command:
                    raise NotImplementedError("Native cannot replay this command losslessly")
                arguments_payload = {"argv": request["argv"], "input": request["input"]} if request["input"] else {"argv": request["argv"]}
                response = {"returncode": turn.exit_code, "stdout": turn.stdout, "stderr": turn.stderr} if turn.status == ToolStatus.SUCCEEDED else {"status": turn.status.value, "error": turn.error, "returncode": turn.exit_code, "stdout": turn.stdout, "stderr": turn.stderr}
                call = {"id": turn.call_id, "type": "function", "function": {"name": "run_command", "arguments": json.dumps(arguments_payload, ensure_ascii=False)}}
                if last == "assistant" and "tool_calls" not in messages[-1]:
                    messages[-1]["tool_calls"] = [call]
                elif last in ("user", "assistant", "tool"):
                    messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
                else:
                    raise NotImplementedError("Native cannot replay this tool order")
                messages.append({"role": "tool", "tool_call_id": turn.call_id, "content": json.dumps(response, ensure_ascii=False)})
                last = "tool"
            elif isinstance(turn, CustomToolCall):
                if turn.harness_name != "native" or last not in ("user", "assistant", "tool"):
                    raise NotImplementedError("Native cannot replay this tool call")
                if not isinstance(turn.request, Mapping) or not isinstance(turn.response, Mapping):
                    raise NotImplementedError("Native cannot replay this tool payload")
                arguments = json.dumps(dict(turn.request), ensure_ascii=False, allow_nan=False)
                if set(turn.request) == {"_native_raw_arguments"} and isinstance(turn.request["_native_raw_arguments"], str):
                    raw = turn.request["_native_raw_arguments"]
                    try:
                        NativeProtocol.parseToolArguments(raw)
                    except ValueError:
                        arguments = raw
                call = {"id": turn.call_id, "type": "function", "function": {"name": turn.name, "arguments": arguments}}
                if last == "assistant" and "tool_calls" not in messages[-1]:
                    messages[-1]["tool_calls"] = [call]
                else:
                    messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
                messages.append({"role": "tool", "tool_call_id": turn.call_id,
                                 "content": json.dumps(dict(turn.response), ensure_ascii=False, allow_nan=False)})
                last = "tool"
            else:
                raise NotImplementedError(f"Native cannot represent {type(turn).__name__}")
        return NativeContext(messages, len(context.turns))

    def deserialize(self, source):
        if not isinstance(source, NativeContext):
            raise TypeError("source must be NativeContext")
        turns = []
        cursor = source.cursor
        while cursor < len(source.messages):
            message = source.messages[cursor]
            if message.get("role") == "assistant":
                reasoning = message.get("reasoning_content")
                content = message.get("content")
                if reasoning is not None:
                    if not isinstance(reasoning, str):
                        raise ValueError("Invalid native reasoning")
                    turns.append(Reasoning(ReasoningState.FULL, reasoning))
                if content is not None:
                    if not isinstance(content, str):
                        raise ValueError("Invalid native answer")
                    if content:
                        turns.append(Answer(content))
            elif message.get("role") == "tool":
                turns.append(self._toolTurn(source.messages[:cursor], message))
            else:
                raise ValueError("Unsupported native message")
            cursor += 1
        source.cursor = cursor
        return turns

    @staticmethod
    def _toolTurn(previous, message):
        matches = [call for item in previous if item.get("role") == "assistant" for call in item.get("tool_calls", []) if call.get("id") == message.get("tool_call_id")]
        if not matches:
            raise ValueError("Native tool result has no request")
        call = matches[-1]
        function = call["function"]
        response = NativeProtocol.parseStrictJson(message["content"])
        if not isinstance(response, dict):
            raise ValueError("Invalid native tool result")
        try:
            request = NativeProtocol.parseToolArguments(function["arguments"])
        except ValueError:
            request = {"_native_raw_arguments": function["arguments"]}
        status = ToolStatus(response.get("status", "succeeded"))
        error = response.get("error")
        if function["name"] == "run_command":
            try:
                values = NativeTools.validateRunCommand(function["arguments"])
            except ValueError:
                pass
            else:
                allowed = {"status", "error", "returncode", "stdout", "stderr"}
                if set(response) - allowed:
                    raise ValueError("Unsupported native command result")
                if status == ToolStatus.SUCCEEDED and set(response) != {"returncode", "stdout", "stderr"}:
                    raise ValueError("Incomplete native command result")
                return BashToolCall(call["id"], status, shlex.join(values["argv"]),
                                    response.get("stdout", ""), response.get("stderr", ""),
                                    input=values["input"] or None, exit_code=response.get("returncode"), error=error)
        return CustomToolCall(call["id"], status, "native", function["name"], request, response, error)

    def tokenUsage(self, context, unit):
        return None
