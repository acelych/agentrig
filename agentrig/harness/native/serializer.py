"""Native's stateless projection of caller-owned conversational history."""

import json
import math
import shlex
from collections.abc import Mapping
from pathlib import Path

from ..serializer import HarnessContext, HarnessSerializer
from ...utils.context import (
    Answer, BashToolCall, CustomToolCall, Prompt, Reasoning, ReasoningState,
)
from ...utils.status import Status


class NativeContext(HarnessContext):
    def __init__(self, messages):
        self.messages = messages


class NativeSerializer(HarnessSerializer):
    @classmethod
    def parseStrictJson(cls, text):
        if not isinstance(text, str):
            raise ValueError("JSON text is required")

        def finiteFloat(value):
            number = float(value)
            if not math.isfinite(number):
                raise ValueError("JSON numbers must be finite")
            return number

        def rejectConstant(value):
            raise ValueError(f"Invalid JSON constant: {value}")

        def rejectDuplicateKeys(pairs):
            document = {}
            for key, item in pairs:
                if key in document:
                    raise ValueError(f"Duplicate JSON key: {key}")
                document[key] = item
            return document

        return json.loads(
            text,
            parse_float=finiteFloat,
            parse_constant=rejectConstant,
            object_pairs_hook=rejectDuplicateKeys,
        )

    @classmethod
    def parseToolArguments(cls, arguments):
        try:
            value = cls.parseStrictJson(arguments)
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"arguments must be a strict JSON object: {error}"
            ) from error
        if not isinstance(value, dict):
            raise ValueError("arguments must be a JSON object")
        return value

    @classmethod
    def validateRunCommand(cls, arguments):
        values = cls.parseToolArguments(arguments)
        if set(values) - {"argv", "input"}:
            raise ValueError("run_command has unknown parameters")
        argv = values.get("argv")
        if not isinstance(argv, list) or not argv or any(not isinstance(item, str) for item in argv):
            raise ValueError("run_command argv must be a nonempty array of strings")
        if not argv[0] or any("\0" in item for item in argv):
            raise ValueError("run_command argv is invalid")
        input = values.get("input", "")
        if not isinstance(input, str) or "\0" in input:
            raise ValueError("run_command input must be a string without NUL")
        try:
            for item in argv:
                item.encode("utf-8")
            input.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError("run_command arguments must be UTF-8 encodable") from error
        return {"argv": list(argv), "input": input}

    @staticmethod
    def partialAssistantMessage(body):
        choices = body.get("choices") if isinstance(body, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else None
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
            return None
        partial = {"role": "assistant"}
        reasoning_content = message.get("reasoning_content")
        reasoning_alias = message.get("reasoning")
        content = message.get("content")
        if isinstance(reasoning_content, str) and (reasoning_content or not isinstance(reasoning_alias, str)):
            partial["reasoning_content"] = reasoning_content
        elif isinstance(reasoning_alias, str):
            partial["reasoning_content"] = reasoning_alias
        if isinstance(content, str) and content:
            partial["content"] = content
        return partial if len(partial) > 1 else None

    @classmethod
    def parseCompletion(cls, body):
        if not isinstance(body, dict):
            raise ValueError("Model response is not a JSON object")
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ValueError("Model response has no completion choice")
        choice = choices[0]
        finish = choice.get("finish_reason")
        if finish in ("length", "content_filter"):
            raise ValueError(f"Model response was incomplete: {finish}")
        if finish not in ("stop", "tool_calls"):
            raise ValueError("Model response had an invalid finish reason")
        message = choice.get("message")
        if not isinstance(message, dict):
            raise ValueError("Model response has no assistant message")
        if message.get("role", "assistant") != "assistant":
            raise ValueError("Model response message is not an assistant role")
        if message.get("function_call") is not None:
            raise ValueError("Unsupported assistant field: function_call")
        refusal = message.get("refusal")
        if refusal is not None:
            if not isinstance(refusal, str):
                raise ValueError("Model response refusal must be text or null")
            if refusal.strip():
                raise ValueError(f"Model refused response: {refusal.strip()}")
        content = message.get("content")
        reasoning_content = message.get("reasoning_content")
        reasoning_alias = message.get("reasoning")
        if content is not None and not isinstance(content, str):
            raise ValueError("Model response content must be text or null")
        if reasoning_content is not None and not isinstance(reasoning_content, str):
            raise ValueError("Model reasoning_content must be text or null")
        if reasoning_alias is not None and not isinstance(reasoning_alias, str):
            raise ValueError("Model reasoning must be text or null")
        reasoning = (
            reasoning_content
            if reasoning_content
            else (reasoning_alias if reasoning_alias is not None else reasoning_content)
        )
        rawCalls = message.get("tool_calls")
        calls = []
        if rawCalls is not None:
            if not isinstance(rawCalls, list):
                raise ValueError("Model tool calls must be an array")
            seen = set()
            for item in rawCalls:
                if not isinstance(item, dict) or not {"id", "type", "function"} <= set(item):
                    raise ValueError("Invalid model tool call")
                identifier = item.get("id")
                function = item.get("function")
                if not isinstance(identifier, str) or not identifier or identifier in seen:
                    raise ValueError("Model tool call ids must be unique nonempty strings")
                seen.add(identifier)
                if item.get("type") != "function" or not isinstance(function, dict):
                    raise ValueError("Model tool call must contain a function")
                if not {"name", "arguments"} <= set(function):
                    raise ValueError("Invalid model function")
                name, arguments = function.get("name"), function.get("arguments")
                if not isinstance(name, str) or not name or not isinstance(arguments, str):
                    raise ValueError("Invalid model function")
                calls.append({"id": identifier, "name": name, "arguments": arguments})
        if finish == "tool_calls" and not calls:
            raise ValueError("Model response finished for tool calls without requests")
        if finish == "stop" and calls:
            raise ValueError("Model response stopped with unresolved tool calls")
        if not calls and (content is None or not content.strip()):
            raise ValueError("Model response has no final text")
        return {"content": content or "", "tool_calls": tuple(calls), "reasoning": reasoning}

    def serialize(self, context, workspace):
        context.validate()
        if not isinstance(workspace, (str, Path)):
            raise TypeError("workspace must be str or Path")
        workspace = Path(workspace)
        system = context.persist.system
        project = context.persist.project
        files = [
            {"path": str(path if path.is_absolute() else workspace / path),
             "content": self._readFile(path, workspace)}
            for path in project.files
        ]
        skills = self._resolveSkills(system.skills, workspace)
        persistent = {"meta": system.meta, "tools": system.tools, "skills": skills,
                      "project_texts": project.texts, "project_files": files}
        messages = [{"role": "system", "content": json.dumps(persistent, ensure_ascii=False)}]
        last = "system"
        for turn in context.turns:
            if isinstance(turn, Prompt):
                attachments = [
                    {"path": str(path if path.is_absolute() else workspace / path),
                     "content": self._readFile(path, workspace)}
                    for path in turn.files
                ]
                references = self._resolveSkills(system.skills, workspace, turn.skills)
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
                    request = self.validateRunCommand(json.dumps(payload, ensure_ascii=False))
                except ValueError as error:
                    raise NotImplementedError("Native cannot replay this command") from error
                if shlex.join(argv) != turn.command:
                    raise NotImplementedError("Native cannot replay this command losslessly")
                arguments_payload = {"argv": request["argv"], "input": request["input"]} if request["input"] else {"argv": request["argv"]}
                response = {"returncode": turn.exit_code, "stdout": turn.stdout, "stderr": turn.stderr}
                if turn.status is not Status.SUCCEEDED:
                    response.update(status=turn.status.name.lower(), error=turn.error)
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
                        self.parseToolArguments(raw)
                    except ValueError:
                        arguments = raw
                call = {"id": turn.call_id, "type": "function", "function": {"name": turn.name, "arguments": arguments}}
                reply = {"role": "tool", "tool_call_id": turn.call_id,
                         "content": json.dumps(dict(turn.response), ensure_ascii=False, allow_nan=False)}
                try:
                    replayed, = self.deserialize(NativeContext([
                        {"role": "assistant", "tool_calls": [call]}, reply,
                    ]))
                except (TypeError, ValueError) as error:
                    raise NotImplementedError("Native cannot replay this tool response") from error
                expected = turn.toJson()
                actual = replayed.toJson()
                actual["id"] = expected["id"]
                if actual != expected:
                    raise NotImplementedError("Native cannot replay this custom tool call losslessly")
                if last == "assistant" and "tool_calls" not in messages[-1]:
                    messages[-1]["tool_calls"] = [call]
                else:
                    messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
                messages.append(reply)
                last = "tool"
            else:
                raise NotImplementedError(f"Native cannot represent {type(turn).__name__}")
        return NativeContext(messages)

    def deserialize(self, source):
        if not isinstance(source, NativeContext):
            raise TypeError("source must be NativeContext")

        def toolTurn(previous, message):
            matches = [call for item in previous if item.get("role") == "assistant"
                       for call in item.get("tool_calls", [])
                       if call.get("id") == message.get("tool_call_id")]
            if not matches:
                raise ValueError("Native tool result has no request")
            call = matches[-1]
            function = call["function"]
            response = self.parseStrictJson(message["content"])
            if not isinstance(response, dict):
                raise ValueError("Invalid native tool result")
            try:
                request = self.parseToolArguments(function["arguments"])
            except ValueError:
                request = {"_native_raw_arguments": function["arguments"]}
            wire_status = response.get("status", "succeeded")
            status = next((item for item in Status if item.name.lower() == wire_status), None)
            if status is None or status in (Status.PENDING, Status.RUNNING):
                raise ValueError("Invalid native tool result status")
            error = response.get("error")
            if function["name"] == "run_command":
                try:
                    values = self.validateRunCommand(function["arguments"])
                except ValueError:
                    pass
                else:
                    allowed = {"status", "error", "returncode", "stdout", "stderr"}
                    if set(response) - allowed:
                        raise ValueError("Unsupported native command result")
                    if status is Status.SUCCEEDED and set(response) != {"returncode", "stdout", "stderr"}:
                        raise ValueError("Incomplete native command result")
                    return BashToolCall(call["id"], status, shlex.join(values["argv"]),
                                        response.get("stdout", ""), response.get("stderr", ""),
                                        input=values["input"] or None,
                                        exit_code=response.get("returncode"), error=error)
            return CustomToolCall(call["id"], status, "native", function["name"],
                                  request, response, error)

        turns = []
        for cursor, message in enumerate(source.messages):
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
                turns.append(toolTurn(source.messages[:cursor], message))
            elif message.get("role") in ("system", "user"):
                continue
            else:
                raise ValueError("Unsupported native message")
        return turns

    def tokenUsage(self, context, unit):
        return None
