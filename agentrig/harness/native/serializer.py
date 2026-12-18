"""Native's stateless projection of caller-owned conversational history."""

import json
import shlex
from pathlib import Path

from ..serializer import HarnessContext, HarnessSerializer
from ...utils.context import (
    AgentContext, Answer, BashToolCall, Compaction, CustomToolCall, CustomToolDesc,
    PersistContext, Prompt, Reasoning, ReasoningState, ToolDesc,
)
from ...utils.misc import File, Json, Status


class NativeContext(HarnessContext):
    def __init__(self, messages):
        self.messages = messages


class NativeSerializer(HarnessSerializer):
    @staticmethod
    def parseToolArguments(arguments):
        try:
            value = Json.loads(arguments)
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
        if not isinstance(context, AgentContext):
            raise TypeError("Native serialization requires AgentContext")
        if not isinstance(workspace, (str, Path)):
            raise TypeError("workspace must be str or Path")
        if any(isinstance(turn, Compaction) for turn in context.turns):
            raise NotImplementedError("Native cannot represent Compaction")
        workspace = Path(workspace)
        persist = context.persist
        if any(isinstance(tool, CustomToolDesc) for tool in persist.tools):
            raise NotImplementedError("Native cannot represent product-specific tool declarations")

        def fileMaterial(path):
            resolved = path if path.is_absolute() else workspace / path
            if not resolved.is_file():
                raise ValueError(f"Context file is missing or not a regular file: {resolved}")
            text = resolved.read_text(encoding="utf-8")
            if text.startswith("%PDF-") or "\0" in text:
                raise ValueError(f"Context instruction must be UTF-8 text: {resolved}")
            material = {"path": str(resolved), "content": text}
            if resolved != path:
                material["source"] = str(path)
            return material

        def skillsMaterial(names=None):
            resolved = self._resolveSkills(persist.skills, workspace, names)
            for skill in resolved:
                _, body = persist.skills[skill["name"]]
                if isinstance(body, Path) and str(body) != skill["path"]:
                    skill["source"] = str(body)
            return resolved

        def needsEnvelope(text):
            if not text.lstrip().startswith("{"):
                return False
            try:
                value = Json.loads(text)
            except ValueError:
                return False
            return isinstance(value, dict) and value.keys() == {"agentrig"}

        messages = []
        if persist.instructions or persist.tools or persist.skills or (
            persist.system is not None and needsEnvelope(persist.system)
        ):
            document = {"system": persist.system, "instructions": [
                fileMaterial(entry) if isinstance(entry, Path) else entry
                for entry in persist.instructions
            ], "tools": [tool.toJson() for tool in persist.tools], "skills": skillsMaterial()}
            messages.append({"role": "system", "content": json.dumps({"agentrig": document}, ensure_ascii=False)})
        elif persist.system is not None:
            messages.append({"role": "system", "content": persist.system})

        last = "system"
        for turn in context.turns:
            if isinstance(turn, Prompt):
                message = {"role": "user", "content": turn.content, "_turn_ids": [turn.id]}
                if isinstance(turn.content, list):
                    parts = []
                    for item in turn.content:
                        if isinstance(item, str):
                            parts.append({"type": "text", "text": item})
                        elif isinstance(item, File):
                            data = self._readFile(item.path, workspace)
                            if data.startswith("data:application/pdf;base64,"):
                                parts.append({"type": "file", "file": {"filename": item.path.name, "file_data": data}})
                            elif data.startswith(("data:image/png;base64,", "data:image/jpeg;base64,",
                                                  "data:image/webp;base64,")):
                                parts.append({"type": "image_url", "image_url": {"url": data}})
                            else:
                                parts.append({"type": "text", "text": f"File: {item.path}\n{data}"})
                        else:
                            for skill in skillsMaterial(item):
                                parts.append({"type": "text", "text": json.dumps({"skill": skill}, ensure_ascii=False)})
                    message["content"] = parts
                    # The private inverse uses references, never data URLs from the wire parts.
                    message["_prompt_content"] = turn.toJson()["content"]
                messages.append(message)
                last = "user"
            elif isinstance(turn, Answer):
                if (
                    last == "assistant"
                    and messages[-1].get("content") is None
                    and "reasoning_content" in messages[-1]
                ):
                    messages[-1]["content"] = turn.content
                    messages[-1]["_turn_ids"].append(turn.id)
                elif last in ("system", "user", "tool"):
                    messages.append({"role": "assistant", "content": turn.content, "_turn_ids": [turn.id]})
                else:
                    raise NotImplementedError("Native cannot represent this Answer order")
                last = "assistant"
            elif isinstance(turn, Reasoning):
                if (
                    turn.state != ReasoningState.FULL
                    or turn.content is None
                    or last not in ("system", "user", "tool")
                ):
                    raise NotImplementedError(
                        "Native cannot represent this Reasoning order"
                    )
                messages.append({
                    "role": "assistant",
                    "content": None,
                    "reasoning_content": turn.content,
                    "_turn_ids": [turn.id],
                })
                last = "assistant"
            elif isinstance(turn, (BashToolCall, CustomToolCall)):
                if isinstance(turn, BashToolCall):
                    if turn.workdir is not None:
                        raise NotImplementedError("Native cannot replay this tool workdir")
                    name = "run_command"
                    try:
                        argv = shlex.split(turn.command)
                        payload = {"argv": argv}
                        if turn.input is not None:
                            payload["input"] = turn.input
                        arguments = json.dumps(payload, ensure_ascii=False)
                        self.validateRunCommand(arguments)
                    except ValueError as error:
                        raise NotImplementedError("Native cannot replay this command") from error
                    if shlex.join(argv) != turn.command:
                        raise NotImplementedError("Native cannot replay this command losslessly")
                    response = {"returncode": turn.exit_code, "stdout": turn.stdout, "stderr": turn.stderr}
                    if turn.status is not Status.SUCCEEDED:
                        response.update(status=turn.status.name.lower(), error=turn.error)
                else:
                    if turn.harness_name != "native":
                        raise NotImplementedError("Native cannot replay this tool call")
                    name, request, response = turn.name, turn.request, dict(turn.response)
                    if (response.get("status", "succeeded") != turn.status.name.lower()
                            or response.get("error") != turn.error):
                        raise NotImplementedError("Native cannot replay this tool status or error losslessly")

                    arguments = None
                    if request.keys() == {"_native_raw_arguments"}:
                        raw = request["_native_raw_arguments"]
                        if isinstance(raw, str):
                            try:
                                self.parseToolArguments(raw)
                            except ValueError:
                                arguments = raw
                    if arguments is None:
                        arguments = json.dumps(dict(request), ensure_ascii=False, allow_nan=False)
                        if name == "run_command":
                            try:
                                self.validateRunCommand(arguments)
                            except ValueError:
                                pass
                            else:
                                # A valid command with output becomes BashToolCall or is rejected.
                                if (turn.status is Status.SUCCEEDED
                                        or {"returncode", "stdout", "stderr"} & response.keys()):
                                    raise NotImplementedError("Native cannot replay this custom command losslessly")
                call = {"id": turn.call_id, "type": "function", "function": {"name": name, "arguments": arguments}}
                if last == "assistant" and "tool_calls" not in messages[-1]:
                    messages[-1]["tool_calls"] = [call]
                else:
                    messages.append({"role": "assistant", "content": None, "tool_calls": [call]})
                messages.append({"role": "tool", "tool_call_id": turn.call_id, "_turn_ids": [turn.id],
                                 "content": json.dumps(response, ensure_ascii=False, allow_nan=False)})
                last = "tool"
            else:
                raise NotImplementedError(f"Native cannot represent {type(turn).__name__}")
        return NativeContext(messages)

    def deserialize(self, actx, hctx):
        if not isinstance(actx, AgentContext) or not isinstance(hctx, NativeContext):
            raise TypeError("Native deserialization requires AgentContext and NativeContext")
        if not isinstance(hctx.messages, list):
            raise ValueError("Native messages must be a list")

        def toolTurn(call, message):
            function = call["function"]
            content = message.get("content")
            if not isinstance(content, str):
                raise ValueError("Invalid native tool result")
            response = Json.loads(content)
            if not isinstance(response, dict):
                raise ValueError("Invalid native tool result")
            try:
                request = self.parseToolArguments(function["arguments"])
            except ValueError:
                request = {"_native_raw_arguments": function["arguments"]}
            wire_status = response.get("status", "succeeded")
            status = next((item for item in Status if item.name.lower() == wire_status), None)
            if status is None or status in (Status.PENDING, Status.RUNNING, Status.UPDATED):
                raise ValueError("Invalid native tool result status")
            error = response.get("error")
            if function["name"] == "run_command":
                try:
                    values = self.validateRunCommand(function["arguments"])
                except ValueError:
                    pass
                else:
                    output = {"returncode", "stdout", "stderr"}
                    if output <= response.keys() and not response.keys() - output - {"status", "error"}:
                        return BashToolCall(call["id"], status, shlex.join(values["argv"]),
                                            response["stdout"], response["stderr"],
                                            input=request.get("input"),
                                            exit_code=response["returncode"], error=error)
                    if status is Status.SUCCEEDED or output & response.keys():
                        raise ValueError("Incomplete native command result")
            return CustomToolCall(call["id"], status, "native", function["name"],
                                  request, response, error)

        def envelope(content):
            if not isinstance(content, str):
                raise NotImplementedError("Native system content must be text")
            if content.lstrip().startswith("{"):
                try:
                    value = Json.loads(content)
                except ValueError:
                    return None
                if isinstance(value, dict) and value.keys() == {"agentrig"}:
                    if not isinstance(value["agentrig"], dict):
                        raise ValueError("Invalid Native context envelope")
                    return value["agentrig"]
            return None

        def materialPath(material):
            path, source = material.get("path"), material.get("source", material.get("path"))
            if not isinstance(path, str) or not isinstance(source, str):
                raise ValueError("Invalid Native material path")
            result = Path(source)
            if source != path and (result.is_absolute() or (
                result.parts and Path(path).parts[-len(result.parts):] != result.parts
            )):
                raise ValueError("Native material source does not match its resolved path")
            return result

        def filePath(material):
            if (not isinstance(material, dict) or set(material) - {"path", "content", "source"}
                    or not isinstance(material.get("content"), str)):
                raise ValueError("Invalid Native file material")
            return materialPath(material)

        def skillMaterial(material):
            if not isinstance(material, dict) or not isinstance(material.get("name"), str) or not material["name"]:
                raise ValueError("Invalid Native skill name")
            cue = material.get("cue")
            if not isinstance(cue, str):
                raise ValueError("Invalid Native skill cue")
            fields = set(material) - {"name", "cue"}
            if fields == {"content"} and isinstance(material["content"], str):
                return material["name"], (cue, material["content"])
            if fields in ({"path"}, {"path", "source"}):
                return material["name"], (cue, materialPath(material))
            raise ValueError("Invalid Native skill source")

        persist = None
        turns = []
        pending = []
        started = False
        previous = actx.turns[-1] if actx.turns else None
        seen = set()
        explicit_ids = set()
        for message in hctx.messages:
            if not isinstance(message, dict):
                raise ValueError("Invalid Native message")
            role = message.get("role")
            if message.get("name") is not None:
                raise NotImplementedError("Native cannot represent named message participants")
            if pending and role != "tool":
                raise ValueError("Native tool requests are missing results")
            translated = []
            if role == "system":
                if started:
                    raise NotImplementedError("Native cannot move system guidance before an interaction")
                content = message.get("content")
                document = envelope(content)
                if document is None:
                    fragment = PersistContext(system=content)
                else:
                    PersistContext.validateKeys(document, ("system", "instructions", "tools", "skills"))
                    if not all(isinstance(document[key], list) for key in ("instructions", "tools", "skills")):
                        raise ValueError("Invalid Native system material")
                    skills = {}
                    for material in document["skills"]:
                        name, skill = skillMaterial(material)
                        if name in skills:
                            raise ValueError("Duplicate Native skill declaration")
                        skills[name] = skill
                    tools = [ToolDesc.fromJson(tool) for tool in document["tools"]]
                    if any(isinstance(tool, CustomToolDesc) for tool in tools):
                        raise NotImplementedError("Native cannot represent product-specific tool declarations")
                    fragment = PersistContext(document["system"], [
                        entry if isinstance(entry, str) else filePath(entry)
                        for entry in document["instructions"]
                    ], tools, skills)
                if persist is None:
                    persist = fragment
                else:
                    if persist.system is not None and fragment.system is not None:
                        raise NotImplementedError("Native cannot preserve multiple base system messages")
                    persist.merge(fragment)
            elif role == "user":
                content = message.get("content")
                if isinstance(content, str) and "_prompt_content" not in message:
                    translated.append(Prompt(content))
                elif isinstance(content, list) and "_prompt_content" in message:
                    ids = message.get("_turn_ids")
                    if not isinstance(ids, list) or len(ids) != 1:
                        raise ValueError("Invalid Native prompt identity")
                    prompt = Prompt.fromJson({"type": "prompt", "id": ids[0], "content": message["_prompt_content"]})
                    if not isinstance(prompt.content, list):
                        raise ValueError("Invalid Native prompt sources")
                    for item in prompt.content:
                        if isinstance(item, set):
                            for name in item:
                                if name not in actx.persist.skills and (persist is None or name not in persist.skills):
                                    raise ValueError("Unregistered Native prompt skill")
                    translated.append(prompt)
                else:
                    raise NotImplementedError("Native cannot import user parts without their original sources")
            elif role == "assistant":
                if message.get("function_call") is not None or message.get("refusal"):
                    raise NotImplementedError("Unsupported Native assistant message")
                reasoning = message.get("reasoning_content")
                alias = message.get("reasoning")
                if alias is not None and not isinstance(alias, str):
                    raise ValueError("Invalid native reasoning")
                if reasoning in (None, "") and alias is not None:
                    reasoning = alias
                content = message.get("content")
                if reasoning is not None:
                    if not isinstance(reasoning, str):
                        raise ValueError("Invalid native reasoning")
                    translated.append(Reasoning(ReasoningState.FULL, reasoning))
                if content is not None:
                    if not isinstance(content, str):
                        raise ValueError("Invalid native answer")
                    translated.append(Answer(content))
                calls = message.get("tool_calls")
                if calls is not None:
                    # Reuse the completion protocol to validate call identities and shapes.
                    if calls or not isinstance(calls, list):
                        self.parseCompletion({"choices": [{"finish_reason": "tool_calls", "message": message}]})
                        pending = list(reversed(calls))
            elif role == "tool":
                if not pending or message.get("tool_call_id") != pending[-1]["id"]:
                    raise ValueError("Native tool result has no matching next request")
                translated.append(toolTurn(pending.pop(), message))
            else:
                raise NotImplementedError("Unsupported native message role")
            if role != "system":
                started = True
            has_explicit_ids = "_turn_ids" in message
            if has_explicit_ids:
                ids = message["_turn_ids"]
                if not isinstance(ids, list) or len(ids) != len(translated):
                    raise ValueError("Invalid Native turn identities")
                for turn, identifier in zip(translated, ids):
                    turn.id = identifier
            for turn in translated:
                turn.validate()
                if turn.id in seen:
                    raise ValueError("Duplicate Native turn identity")
                if (isinstance(turn, Reasoning) and isinstance(previous, (Reasoning, Answer))
                        or isinstance(turn, Answer) and isinstance(previous, Answer)):
                    raise NotImplementedError("Native cannot replay this assistant message order")
                seen.add(turn.id)
                if has_explicit_ids:
                    explicit_ids.add(turn.id)
                previous = turn
            turns.extend(translated)
        if pending:
            raise ValueError("Native tool requests are missing results")
        if explicit_ids and any(turn.id in explicit_ids for turn in actx.turns):
            raise ValueError("Duplicate Native turn identity")
        if persist is not None:
            actx.persist.merge(persist)
        actx.turns.extend(turns)
        return persist, turns or None

    def tokenUsage(self, context, unit):
        return None
