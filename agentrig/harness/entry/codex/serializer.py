"""Stateless Codex context projection and JSONL translation."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
from uuid import uuid5, NAMESPACE_URL

from ...serializer import HarnessContext, HarnessSerializer
from ....utils.context import (
    AgentContext, Answer, BashToolCall, Compaction, CustomToolCall, File,
    Prompt, Reasoning, ReasoningState, ToolCall,
)
from ....utils.misc import Status


class CodexContext(HarnessContext):
    """The complete product-private input for one stateless Codex invocation."""

    def __init__(self, system, rollout, prompt, files, workspace, events=None, thread_id=None):
        self.system = system
        self.rollout = tuple(rollout)
        self.prompt = prompt
        self.files = tuple(files)
        self.workspace = Path(workspace)
        self.events = [] if events is None else list(events)
        self.thread_id = thread_id
        self.token_usage: int | None = None


class CodexSerializer(HarnessSerializer):
    """Project public context into a minimal Codex rollout without retaining state."""

    def _textMaterial(self, value, workspace):
        path = value if value.is_absolute() else workspace / value
        file = File(path)
        content, media = file.read()
        if media != "text/plain" and not media.startswith("text/"):
            raise NotImplementedError("Codex cannot use a non-text instruction file")
        return content

    def _resolveSkills(self, skills, workspace, names=None):
        resolved = super()._resolveSkills(skills, workspace, names)
        for skill in resolved:
            if "path" not in skill:
                continue
            path = Path(skill.pop("path"))
            source = path / "SKILL.md" if path.is_dir() else path
            if not source.is_file():
                raise ValueError(f"Skill body is missing: {source}")
            skill["content"] = source.read_text(encoding="utf-8")
        return resolved

    def _system(self, persist, workspace):
        pieces = []
        if persist.system is not None:
            pieces.append(persist.system)
        for entry in persist.instructions:
            pieces.append(self._textMaterial(entry, workspace) if isinstance(entry, Path) else entry)
        for skill in self._resolveSkills(persist.skills, workspace):
            pieces.append(f"Skill {skill['name']}\n{skill['cue']}\n{skill['content']}")
        return "\n\n".join(piece for piece in pieces if piece)

    def promptParts(self, content, workspace, skills):
        parts = []
        for item in (content if isinstance(content, list) else [content]):
            if isinstance(item, str):
                parts.append(("text", item))
            elif isinstance(item, File):
                data, media = item.read()
                if media.startswith("image/"):
                    parts.append(("image", item, media, data))
                elif media == "application/pdf":
                    raise NotImplementedError(Status.UNSUPPORTED_PDF)
                else:
                    parts.append(("text", data))
            elif isinstance(item, set):
                for skill in self._resolveSkills(skills, workspace, item):
                    parts.append(("text", skill["content"]))
            else:
                raise NotImplementedError("Codex cannot represent prompt content")
        return parts

    def _responseItem(self, turn, workspace, skills, ordinal):
        stamp = {"timestamp": "1970-01-01T00:00:00Z", "ordinal": ordinal}
        if isinstance(turn, Prompt):
            parts = [
                {"type": "input_image", "image_url": f"data:{part[2]};base64,{part[3]}"}
                if part[0] == "image" else {"type": "input_text", "text": part[1]}
                for part in self.promptParts(turn.content, workspace, skills)
            ]
            return stamp | {"type": "response_item", "payload": {
                "type": "message", "id": turn.id, "role": "user", "content": parts,
            }}
        if isinstance(turn, Answer):
            return stamp | {"type": "response_item", "payload": {
                "type": "message", "id": turn.id, "role": "assistant", "content": [{"type": "output_text", "text": turn.content}],
            }}
        if isinstance(turn, Reasoning):
            if turn.state not in (ReasoningState.FULL, ReasoningState.SUMMARY) or turn.content is None:
                raise NotImplementedError("Codex cannot replay reasoning without text")
            return stamp | {"type": "response_item", "payload": {
                "type": "reasoning", "id": turn.id, "summary": [{"type": "summary_text", "text": turn.content}],
            }}
        if isinstance(turn, CustomToolCall):
            if (turn.harness_name != "codex" or turn.response.get("type") != turn.name
                    or turn.response.get("id") != turn.call_id):
                raise NotImplementedError("Codex cannot replay a foreign custom tool")
            call = {"type": "function_call", "id": turn.id, "call_id": turn.call_id,
                    "name": turn.name, "arguments": json.dumps(turn.request, ensure_ascii=False)}
            output = {"type": "function_call_output", "call_id": turn.call_id,
                      "output": json.dumps(turn.response, ensure_ascii=False)}
        elif isinstance(turn, BashToolCall):
            if turn.input is not None or turn.workdir is not None or turn.stderr:
                raise NotImplementedError("Codex cannot replay this bash call losslessly")
            call = {"type": "function_call", "id": turn.id, "call_id": turn.call_id, "name": "exec_command",
                    "arguments": json.dumps({"cmd": turn.command}, ensure_ascii=False)}
            if turn.status in (Status.SUCCEEDED, Status.FAILED):
                output = {"type": "function_call_output", "call_id": turn.call_id,
                          "output": turn.stdout, "exit_code": turn.exit_code}
            else:
                raise NotImplementedError("Codex cannot replay this bash status losslessly")
        else:
            raise NotImplementedError("Codex cannot replay this turn")
        return (stamp | {"type": "response_item", "payload": call},
                stamp | {"ordinal": ordinal + 1, "type": "response_item", "payload": output})

    def _threadId(self, context):
        projection = json.dumps(
            {"persist": context.persist.toJson(), "turns": [turn.toJson() for turn in context.turns]},
            ensure_ascii=False, sort_keys=True,
        )
        return str(uuid5(NAMESPACE_URL, "agentrig:codex:" + projection))

    def serialize(self, context: AgentContext, workspace: Path) -> CodexContext:
        if not isinstance(context, AgentContext):
            raise TypeError("Codex serialization requires AgentContext")
        workspace = Path(workspace)
        if context.persist.tools:
            raise NotImplementedError("Codex does not accept caller-declared tools")
        if not context.turns or not isinstance(context.turns[-1], Prompt):
            raise ValueError("Codex requires the current Prompt to be the last turn")
        prompt = context.turns[-1]
        text, files, saw_text = [], [], False
        for part in self.promptParts(prompt.content, workspace, context.persist.skills):
            if part[0] == "image":
                if saw_text:
                    raise NotImplementedError("Codex requires images before prompt text")
                files.append(part[1])
            else:
                text.append(part[1])
                saw_text = True
        prompt_text, files = "\n".join(text), tuple(files)
        if not prompt_text and not files:
            raise ValueError("Codex prompt cannot be empty")
        rollout = []
        history = context.turns[:-1]
        ordinal = 1
        for turn in history:
            value = self._responseItem(turn, workspace, context.persist.skills, ordinal)
            values = value if isinstance(value, tuple) else (value,)
            rollout.extend(values)
            ordinal += len(values)
        return CodexContext(
            self._system(context.persist, workspace) or None, tuple(rollout), prompt_text, files, workspace,
            thread_id=self._threadId(context) if history else None,
        )

    def _eventTurn(self, event):
        if not isinstance(event, Mapping) or event.get("status") not in {"completed", "failed"}:
            raise ValueError("Codex event is not a completed record")
        kind = event.get("type")
        identifier = event.get("id")
        if not isinstance(identifier, str) or not identifier:
            raise ValueError("Codex event has no identity")
        if kind == "reasoning":
            content = event.get("content", event.get("text"))
            state = ReasoningState.FULL
            if content is None and isinstance(event.get("summary"), list):
                content = "\n".join(item.get("text", "") for item in event["summary"] if isinstance(item, Mapping))
                state = ReasoningState.SUMMARY
            if not isinstance(content, str):
                raise ValueError("Codex reasoning has no text")
            return Reasoning(state, content, id=identifier)
        if kind == "agent_message":
            content = event.get("text")
            if not isinstance(content, str) or not content:
                raise ValueError("Codex answer has no text")
            return Answer(content, id=identifier)
        if kind == "command_execution":
            command = event.get("command")
            output = event.get("aggregated_output", event.get("output", ""))
            code = event.get("exit_code")
            status = event.get("status")
            if not isinstance(command, str) or not isinstance(output, str) or type(code) is not int or status not in {"completed", "failed"}:
                raise ValueError("Codex command execution is incomplete")
            return BashToolCall(identifier, Status.SUCCEEDED if status == "completed" and code == 0 else Status.FAILED,
                                 command, output, "", exit_code=code,
                                 error=None if status == "completed" and code == 0
                                 else output or f"command exited with code {code}")
        # The CLI reports effects, not the patch body, fetched page or subagent transcript.
        # Preserve the terminal item and project only observed inputs into the request.
        if kind == "file_change":
            changes = event.get("changes")
            if not isinstance(changes, list) or not changes or not all(
                isinstance(change, Mapping) and isinstance(change.get("path"), str) and change["path"]
                and change.get("kind") in {"add", "update", "delete"} for change in changes
            ):
                raise ValueError("Invalid Codex file changes")
            request = {}
        elif kind == "todo_list" and isinstance(event.get("items"), list):
            request = {}
        elif kind == "web_search" and isinstance(event.get("query"), str):
            request = {"query": event["query"]}
        elif kind in {"tool_call", "mcp_tool_call", "collab_tool_call"} and isinstance(event.get("tool"), str):
            request = {key: event[key] for key in ("server", "tool", "arguments", "prompt", "receiver_thread_ids")
                       if key in event}
        else:
            raise ValueError("Unknown or incomplete completed Codex item")
        failed = event["status"] == "failed" or event.get("error") is not None
        error = event.get("error")
        if isinstance(error, Mapping):
            error = error.get("message")
        return CustomToolCall(identifier, Status.FAILED if failed else Status.SUCCEEDED,
                              "codex", kind, request, event,
                              error=error if isinstance(error, str) and error else None)

    def deserialize(self, actx, hctx):
        if not isinstance(hctx, CodexContext):
            raise TypeError("source must be CodexContext")
        turns = []
        ids = {turn.id for turn in actx.turns}
        for event in hctx.events:
            if event.get("type") in {"turn.completed", "error", "turn.failed"}:
                continue
            turn = self._eventTurn(event)
            if turn.id in ids:
                turn.id = uuid5(NAMESPACE_URL, f"agentrig:codex:turn:{len(ids)}:{turn.id}").hex
            ids.add(turn.id)
            turns.append(turn)
        if turns:
            actx.turns.extend(turns)
        return None, turns or None
