"""OpenCode product construction and conservative context boundary."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import time
import warnings
from uuid import uuid4

from ..base import Harness, HarnessFactory, RequiredPath
from ..serializer import HarnessContext, HarnessSerializer
from ...utils.config import ApiFormat, ModelSpec
from ...utils.context import (
    Answer, BashToolCall, CustomToolCall, EditToolCall, GrepToolCall, GlobToolCall, Prompt,
    ReadToolCall, Reasoning, ReasoningState, SubagentToolCall, ToolCall, ToolStatus,
    WebFetchToolCall, WriteToolCall,
)


class OpenCodeContext(HarnessContext):
    """Private import document and the turns obtained from this run's export."""

    def __init__(self, document, message, system, workspace):
        self.document = document
        self.message = message
        self.system = system
        self.workspace = workspace
        self.session_id = document["info"]["id"]
        self.existing_ids = {item["info"]["id"] for item in document["messages"]}
        self.consumed = set()
        self.event_error = False

    def readExport(self, document):
        if not isinstance(document, dict) or not isinstance(document.get("info"), dict) or document["info"].get("id") != self.session_id or not isinstance(document.get("messages"), list):
            raise ValueError("Invalid OpenCode export session")
        seen = set()
        exported_parts = set()
        for message in document["messages"]:
            if not isinstance(message, dict) or not isinstance(message.get("info"), dict) or not isinstance(message.get("parts"), list):
                raise ValueError("Invalid OpenCode export message")
            info = message["info"]
            identifier, role = info.get("id"), info.get("role")
            if not isinstance(identifier, str) or identifier in seen or role not in ("user", "assistant"):
                raise ValueError("Invalid OpenCode export message identity")
            seen.add(identifier)
            existing = next((item for item in self.document["messages"] if item["info"]["id"] == identifier), None)
            if existing is None:
                existing = {"info": deepcopy(info), "parts": []}
                self.document["messages"].append(existing)
            for part in message["parts"]:
                if not isinstance(part, dict) or not isinstance(part.get("id"), str) or not part["id"]:
                    raise ValueError("Invalid OpenCode part identity")
                exported_parts.add((identifier, part["id"]))
                if identifier not in self.existing_ids:
                    self._mergePart(existing, part)
            if identifier not in self.existing_ids:
                existing["info"].update(deepcopy(info))
        if not self.consumed.issubset(exported_parts):
            raise ValueError("OpenCode export omitted a consumed part")

    def _mergePart(self, message, part):
        if not isinstance(part, dict) or not isinstance(part.get("id"), str) or not part["id"]:
            raise ValueError("Invalid OpenCode part identity")
        for index, old in enumerate(message["parts"]):
            if old.get("id") == part["id"]:
                if (message["info"]["id"], part["id"]) in self.consumed:
                    if not self._jsonEqual(old, part):
                        raise ValueError("OpenCode consumed part differs from its previous value")
                    return
                message["parts"][index] = deepcopy(part)
                return
        message["parts"].append(deepcopy(part))

    @classmethod
    def _jsonEqual(cls, left, right):
        if isinstance(left, dict) and isinstance(right, dict):
            return left.keys() == right.keys() and all(cls._jsonEqual(left[k], right[k]) for k in left)
        if isinstance(left, list) and isinstance(right, list):
            return len(left) == len(right) and all(cls._jsonEqual(a, b) for a, b in zip(left, right))
        if type(left) in (int, float) and type(right) in (int, float):
            return left == right
        return type(left) is type(right) and left == right

    def readEvent(self, line):
        event = json.loads(line)
        if not isinstance(event, dict) or event.get("sessionID") != self.session_id:
            raise ValueError("Invalid OpenCode event session")
        if event.get("type") == "error":
            self.event_error = True
            return
        kinds = {"text": "text", "reasoning": "reasoning", "tool_use": "tool", "step_start": "step-start", "step_finish": "step-finish"}
        if event.get("type") not in kinds:
            raise ValueError("Invalid OpenCode event type")
        part = event.get("part")
        if (not isinstance(part, dict) or part.get("type") != kinds[event["type"]]
                or part.get("sessionID") != self.session_id
                or not isinstance(part.get("messageID"), str) or not part["messageID"]):
            raise ValueError("Invalid OpenCode event part")
        message = next((item for item in self.document["messages"] if item["info"]["id"] == part["messageID"]), None)
        if message is None:
            message = {"info": {"id": part["messageID"], "role": "assistant"}, "parts": []}
            self.document["messages"].append(message)
        self._mergePart(message, part)


class OpenCodeSerializer(HarnessSerializer):
    """Stateless projection and incremental translation of OpenCode sessions."""

    def _translatePart(self, part):
        if not isinstance(part, dict) or not isinstance(part.get("type"), str):
            raise ValueError("Invalid OpenCode part")
        kind = part["type"]
        if kind in ("text", "reasoning"):
            if not isinstance(part.get("text"), str):
                raise ValueError("Invalid OpenCode text part")
            return Answer(part["text"]) if kind == "text" else Reasoning(ReasoningState.FULL, part["text"])
        elif kind == "tool":
            state = part.get("state")
            if not isinstance(state, dict) or not isinstance(state.get("input"), dict) or not isinstance(part.get("tool"), str) or not part["tool"] or not isinstance(part.get("callID"), str) or not part["callID"]:
                raise ValueError("Invalid OpenCode tool part")
            status = {"completed": ToolStatus.SUCCEEDED, "error": ToolStatus.FAILED,
                      "pending": ToolStatus.CANCELLED, "running": ToolStatus.CANCELLED}.get(state.get("status"))
            if status is None:
                raise ValueError("Invalid OpenCode tool state")
            error = state.get("error") if status == ToolStatus.FAILED else None
            if status == ToolStatus.FAILED and (not isinstance(error, str) or not error):
                raise ValueError("Invalid OpenCode tool error")
            standard = self._standardTool(part, status, error)
            if standard is not None:
                return standard
            else:
                response = {"state": deepcopy(state)}
                if "metadata" in part:
                    response["metadata"] = deepcopy(part["metadata"])
                extra = {key: value for key, value in part.items() if key not in {"id", "sessionID", "messageID", "type", "tool", "callID", "state", "metadata"}}
                if extra:
                    response["extra"] = deepcopy(extra)
                return CustomToolCall(part["callID"], status, "opencode", part["tool"], state["input"], response, error)
        elif kind not in ("step-start", "step-finish", "snapshot", "patch"):
            raise NotImplementedError("Unsupported OpenCode part")

    @staticmethod
    def _grepMatches(output):
        if output == "No files found":
            return ()
        lines = output.splitlines()
        if not lines or re.fullmatch(
            r"Found \d+ matches(?: \(more matches available\))?", lines[0],
        ) is None:
            return None
        matches = []
        path = None
        for line in lines[1:]:
            if not line:
                continue
            found = re.fullmatch(r"  Line (\d+): (.*)", line)
            if found is not None and path is not None:
                matches.append({
                    "path": path, "line": int(found.group(1)),
                    "text": found.group(2),
                })
            elif line.endswith(":") and not line.startswith(" "):
                path = line[:-1]
            elif line == "(Results truncated. Consider using a more specific path or pattern.)":
                continue
            else:
                return None
        count = int(lines[0].split()[1])
        return tuple(matches) if len(matches) == count else None

    @staticmethod
    def _editLine(diff, before, after):
        if not isinstance(diff, str):
            return None
        expected_before = [""] if before == "" else before.splitlines()
        expected_after = [""] if after == "" else after.splitlines()
        lines = diff.splitlines()
        if "\\ No newline at end of file" in lines:
            return None
        changes = []
        index = 0
        while index < len(lines):
            header = re.match(
                r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@",
                lines[index],
            )
            if header is None:
                index += 1
                continue
            old_line = int(header.group(1))
            old_expected = int(header.group(2) or 1)
            new_expected = int(header.group(4) or 1)
            old_seen = new_seen = 0
            index += 1
            current = None
            while index < len(lines) and not lines[index].startswith("@@ "):
                row = lines[index]
                if row.startswith(" "):
                    if current is not None:
                        changes.append(current)
                        current = None
                    old_line += 1
                    old_seen += 1
                    new_seen += 1
                elif row.startswith("-"):
                    if current is None:
                        current = [old_line, [], []]
                    current[1].append(row[1:])
                    old_line += 1
                    old_seen += 1
                elif row.startswith("+"):
                    if current is None:
                        current = [old_line, [], []]
                    current[2].append(row[1:])
                    new_seen += 1
                else:
                    return None
                index += 1
            if current is not None:
                changes.append(current)
            if old_seen != old_expected or new_seen != new_expected:
                return None
        if len(changes) != 1:
            return None
        line, removed, added = changes[0]
        return (
            line if removed == expected_before and added == expected_after
            else None
        )

    @classmethod
    def _standardTool(cls, part, status, error):
        if set(part) - {"id", "sessionID", "messageID", "type", "tool", "callID", "state"}:
            return None
        state = part["state"]
        if set(state) - {"status", "input", "output", "title", "metadata", "time", "error", "raw"}:
            return None
        allowed_metadata = {
            "write": {"diagnostics", "filepath", "exists", "truncated"},
            "glob": {"truncated"},
            "webfetch": {"truncated"},
            "task": {"parentSessionId", "sessionId", "model", "truncated"},
            "read": {"truncated"},
            "edit": {"diff", "diagnostics"},
            "grep": {"matches", "truncated"},
            "bash": {"output", "exit", "truncated"},
        }.get(part["tool"])
        metadata = state.get("metadata")
        if (allowed_metadata is None
                or (metadata is not None and (
                    not isinstance(metadata, dict)
                    or set(metadata) - allowed_metadata
                ))):
            return None
        if status != ToolStatus.SUCCEEDED and state.get("output") not in (None, ""):
            return None
        if status != ToolStatus.SUCCEEDED and isinstance(metadata, dict):
            if part["tool"] in {"write", "glob", "webfetch", "task", "read", "grep"} and metadata.get("truncated") is True:
                return None
            if part["tool"] == "grep" and metadata.get("matches") not in (None, 0):
                return None
            if part["tool"] == "bash" and (
                metadata.get("output") not in (None, "")
                or metadata.get("exit") is not None
                or metadata.get("truncated") is True
            ):
                return None
        turn = cls._standardToolCandidate(part, status, error)
        if turn is None:
            return None
        try:
            tool, _ = cls._standardToolState(turn, 0)
        except (ValueError, TypeError, NotImplementedError):
            return None
        return turn if tool == part["tool"] else None

    @classmethod
    def _standardToolCandidate(cls, part, status, error):
        state = part["state"]
        request = state["input"]
        call_id = part["callID"]
        try:
            metadata = state.get("metadata", {})
            output = state.get("output", "") if status == ToolStatus.SUCCEEDED else ""
            if part["tool"] == "write" and set(request) == {"filePath", "content"}:
                if (not isinstance(metadata, dict)
                        or set(metadata) - {"diagnostics", "filepath", "exists", "truncated"}):
                    return None
                truncated = metadata.get("truncated", False)
                if type(truncated) is not bool or truncated:
                    return None
                existed = metadata.get("exists")
                if existed is not None and type(existed) is not bool:
                    return None
                return WriteToolCall(call_id, status, request["filePath"], request["content"], existed, output, error)
            if part["tool"] == "glob" and set(request) <= {"pattern", "path"}:
                if (not isinstance(output, str) or not isinstance(metadata, dict)
                        or set(metadata) - {"truncated"}):
                    return None
                truncated = metadata.get("truncated", False)
                matches = () if output == "No files found" or not output else tuple(output.splitlines())
                return GlobToolCall(call_id, status, request["pattern"], request.get("path"), matches, truncated, error)
            if part["tool"] == "webfetch" and set(request) <= {"url", "format", "timeout"}:
                if ("timeout" in request or not isinstance(metadata, dict)
                        or set(metadata) - {"truncated"}):
                    return None
                title = state.get("title")
                prefix = request["url"] + " ("
                content_type = (
                    title[len(prefix):-1]
                    if isinstance(title, str) and title.startswith(prefix)
                    and title.endswith(")") else None
                )
                return WebFetchToolCall(call_id, status, request["url"], request.get("format"), output, content_type, metadata.get("truncated", False), error)
            if part["tool"] == "task" and set(request) == {"subagent_type", "description", "prompt"}:
                if (not isinstance(metadata, dict)
                        or set(metadata) - {"parentSessionId", "sessionId", "model", "truncated"}):
                    return None
                truncated = metadata.get("truncated", False)
                if type(truncated) is not bool or truncated:
                    return None
                return SubagentToolCall(call_id, status, request["subagent_type"], request["description"], request["prompt"], output, metadata.get("sessionId"), error)
            if part["tool"] == "read":
                if (set(request) - {"filePath", "offset", "limit"}
                        or not isinstance(request.get("filePath"), str)
                        or not request["filePath"]):
                    return None
                for name in ("offset", "limit"):
                    value = request.get(name)
                    if value is not None and (type(value) is not int or value < 0):
                        return None
                if status == ToolStatus.SUCCEEDED:
                    metadata = state.get("metadata")
                    if (not isinstance(state.get("output"), str)
                            or not isinstance(metadata, dict)
                            or set(metadata) - {"truncated"}
                            or type(metadata.get("truncated")) is not bool):
                        return None
                    content, truncated = state["output"], metadata["truncated"]
                else:
                    content, truncated = "", False
                return ReadToolCall(
                    call_id, status, request["filePath"], content, truncated,
                    request.get("offset"), request.get("limit"), error,
                )
            if part["tool"] == "edit":
                if (set(request) - {"filePath", "oldString", "newString", "replaceAll"}
                        or any(not isinstance(request.get(name), str)
                               for name in ("filePath", "oldString", "newString"))
                        or not request["filePath"]
                        or request.get("replaceAll", False) is not False
                        or status != ToolStatus.SUCCEEDED
                        or state.get("output") != "Edit applied successfully."):
                    return None
                metadata = state.get("metadata")
                if (not isinstance(metadata, dict)
                        or set(metadata) - {"diff", "diagnostics"}):
                    return None
                line = cls._editLine(
                    metadata.get("diff"), request["oldString"],
                    request["newString"],
                )
                if line is None:
                    return None
                return EditToolCall(
                    call_id, status, request["filePath"], line,
                    request["oldString"], request["newString"], error,
                )
            if part["tool"] == "grep":
                if (set(request) - {"pattern", "path", "include"}
                        or not isinstance(request.get("pattern"), str)
                        or (request.get("path") is not None and not isinstance(request["path"], str))
                        or (request.get("include") is not None and not isinstance(request["include"], str))):
                    return None
                if status == ToolStatus.SUCCEEDED:
                    metadata = state.get("metadata")
                    if not isinstance(state.get("output"), str):
                        return None
                    matches = cls._grepMatches(state.get("output"))
                    if (matches is None or not isinstance(metadata, dict)
                            or set(metadata) - {"matches", "truncated"}
                            or type(metadata.get("truncated")) is not bool):
                        return None
                    truncated = metadata["truncated"]
                else:
                    matches, truncated = (), False
                return GrepToolCall(
                    call_id, status, request["pattern"], matches, truncated,
                    request.get("path"), request.get("include"), error,
                )
            if part["tool"] == "bash":
                if (set(request) - {"command", "timeout", "workdir"}
                        or not isinstance(request.get("command"), str)
                        or "timeout" in request
                        or (request.get("workdir") is not None and not isinstance(request["workdir"], str))):
                    return None
                if status == ToolStatus.SUCCEEDED:
                    metadata = state.get("metadata")
                    if (not isinstance(state.get("output"), str)
                            or not isinstance(metadata, dict)
                            or set(metadata) - {"output", "exit", "truncated"}
                            or ("output" in metadata and metadata["output"] != state["output"])
                            or type(metadata.get("truncated")) is not bool
                            or metadata["truncated"]
                            or (metadata.get("exit") is not None and type(metadata["exit"]) is not int)):
                        return None
                    stdout, exit_code = state["output"], metadata.get("exit")
                else:
                    stdout, exit_code = "", None
                return BashToolCall(
                    call_id, status, request["command"], stdout, "",
                    request.get("workdir"), None, exit_code, error,
                )
        except (KeyError, TypeError, ValueError):
            return None
        return None

    @staticmethod
    def _file(path, workspace, optional=False):
        actual = path if path.is_absolute() else workspace / path
        if optional and not actual.exists():
            return None
        if not actual.is_file():
            raise ValueError(f"OpenCode context file is missing or not a regular file: {path}")
        try:
            text = actual.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            raise ValueError(f"OpenCode context file is not readable UTF-8: {path}") from None
        return json.dumps({"path": str(path), "content": text}, ensure_ascii=False)

    @classmethod
    def _prompt(cls, turn, workspace, skills):
        files = [cls._file(path, workspace) for path in turn.files]
        selected = []
        for name in turn.skills:
            if name not in skills:
                raise ValueError(f"Unregistered skill: {name}")
            cue, path = skills[name]
            source = path if path.is_absolute() else workspace / path
            selected.append({"name": name, "cue": cue, "path": str(source)})
        return turn.content + ("\n\nOpenCode context files (JSON):\n" + "\n".join(files) if files else "") + ("\n\nReferenced skills (JSON):\n" + json.dumps(selected, ensure_ascii=False) if selected else "")

    @staticmethod
    def _grepOutput(turn):
        if not turn.matches:
            return "No files found"
        rows = [
            f"Found {len(turn.matches)} matches"
            + (" (more matches available)" if turn.truncated else "")
        ]
        current = None
        for match in turn.matches:
            if set(match) != {"path", "line", "text"}:
                raise NotImplementedError("OpenCode cannot replay this grep match")
            path, line, text = match["path"], match["line"], match["text"]
            if (not isinstance(path, str) or type(line) is not int or line < 1
                    or not isinstance(text, str)):
                raise NotImplementedError("OpenCode cannot replay this grep match")
            if path != current:
                rows.extend(("", f"{path}:"))
                current = path
            rows.append(f"  Line {line}: {text}")
        if turn.truncated:
            rows.extend(("", "(Results truncated. Consider using a more specific path or pattern.)"))
        return "\n".join(rows)

    @classmethod
    def _standardToolState(cls, turn, now):
        if isinstance(turn, WriteToolCall):
            tool = "write"
            request = {"filePath": str(turn.path), "content": turn.content}
            output, title = turn.output, str(turn.path)
            metadata = {"exists": turn.existed}
            empty_result = not turn.output and turn.existed is None
        elif isinstance(turn, GlobToolCall):
            tool = "glob"
            request = {"pattern": turn.pattern}
            if turn.path is not None:
                request["path"] = str(turn.path)
            output = "\n".join(map(str, turn.matches)) if turn.matches else "No files found"
            title, metadata = turn.pattern, {"truncated": turn.truncated}
            empty_result = not turn.matches and not turn.truncated
        elif isinstance(turn, WebFetchToolCall):
            tool = "webfetch"
            request = {"url": turn.url}
            if turn.format is not None:
                request["format"] = turn.format
            output = turn.content
            title = turn.url + (f" ({turn.content_type})" if turn.content_type else "")
            metadata = {"truncated": turn.truncated}
            empty_result = not turn.content and turn.content_type is None and not turn.truncated
        elif isinstance(turn, SubagentToolCall):
            tool = "task"
            request = {"subagent_type": turn.agent_type, "description": turn.description, "prompt": turn.prompt}
            output, title = turn.output, turn.description
            metadata = {"sessionId": turn.task_id}
            empty_result = not turn.output and turn.task_id is None
        elif isinstance(turn, ReadToolCall):
            tool = "read"
            request = {"filePath": str(turn.path)}
            if turn.offset is not None:
                request["offset"] = turn.offset
            if turn.limit is not None:
                request["limit"] = turn.limit
            output, title = turn.content, str(turn.path)
            metadata = {"truncated": turn.truncated}
            empty_result = not turn.content and not turn.truncated
        elif isinstance(turn, EditToolCall):
            if turn.before == "" and turn.line != 1:
                raise NotImplementedError("OpenCode cannot replay this edit line")
            tool = "edit"
            request = {"filePath": str(turn.path), "oldString": turn.before,
                       "newString": turn.after, "replaceAll": False}
            before_lines = [""] if turn.before == "" else turn.before.splitlines()
            after_lines = [""] if turn.after == "" else turn.after.splitlines()
            diff = "\n".join((
                f"@@ -{turn.line},{len(before_lines)} +{turn.line},{len(after_lines)} @@",
                *("-" + line for line in before_lines),
                *("+" + line for line in after_lines),
            ))
            output, title = "Edit applied successfully.", str(turn.path)
            metadata = {"diff": diff}
            empty_result = False
        elif isinstance(turn, GrepToolCall):
            tool = "grep"
            request = {"pattern": turn.pattern}
            if turn.path is not None:
                request["path"] = str(turn.path)
            if turn.include is not None:
                request["include"] = turn.include
            output, title = cls._grepOutput(turn), turn.pattern
            metadata = {"matches": len(turn.matches), "truncated": turn.truncated}
            empty_result = not turn.matches and not turn.truncated
        elif isinstance(turn, BashToolCall):
            if turn.input or turn.stderr:
                raise NotImplementedError("OpenCode cannot replay this bash call losslessly")
            tool = "bash"
            request = {"command": turn.command}
            if turn.workdir is not None:
                request["workdir"] = str(turn.workdir)
            output, title = turn.stdout, turn.command
            metadata = {"output": turn.stdout, "exit": turn.exit_code,
                        "truncated": False}
            empty_result = not turn.stdout and turn.exit_code is None
        else:
            raise NotImplementedError("OpenCode cannot replay this tool call")
        if turn.status == ToolStatus.SUCCEEDED:
            return tool, {"status": "completed", "input": request,
                          "output": output, "title": title,
                          "metadata": metadata,
                          "time": {"start": now, "end": now}}
        if turn.status == ToolStatus.FAILED:
            if turn.error is None or not empty_result:
                raise NotImplementedError("OpenCode cannot replay this failed tool call losslessly")
            return tool, {"status": "error", "input": request,
                          "error": turn.error,
                          "time": {"start": now, "end": now}}
        if turn.status == ToolStatus.CANCELLED:
            if not empty_result:
                raise NotImplementedError("OpenCode cannot replay this cancelled tool call losslessly")
            return tool, {"status": "pending", "input": request,
                          "raw": json.dumps(request, ensure_ascii=False, allow_nan=False)}
        raise NotImplementedError("OpenCode cannot replay a rejected tool call")

    def serialize(self, context, workspace):
        context.validate()
        workspace = Path(workspace)
        system = context.persist.system
        project = context.persist.project
        files = [self._file(path, workspace, path in (Path("AGENTS.md"), Path("CLAUDE.md"))) for path in project.files]
        skills = []
        for name, (cue, path) in system.skills.items():
            source = path if path.is_absolute() else workspace / path
            if not source.exists() or not (source.is_file() or source.is_dir()):
                raise ValueError(f"OpenCode skill path is missing or invalid: {path}")
            skills.append({"name": name, "cue": cue, "path": str(source)})
        guidance = json.dumps({"meta": system.meta, "tools": system.tools, "texts": project.texts,
                               "files": [json.loads(item) for item in files if item is not None], "skills": skills}, ensure_ascii=False)
        session = "ses_" + uuid4().hex
        now = int(time.time() * 1000)
        document = {"info": {"id": session, "slug": uuid4().hex, "title": "Imported context", "version": "1.19.4", "time": {"created": now, "updated": now}}, "messages": []}
        current = context.turns[-1] if context.turns and isinstance(context.turns[-1], Prompt) else None
        history = context.turns[:-1] if current is not None else context.turns
        previous_user = "msg_" + uuid4().hex
        for index, turn in enumerate(history):
            message_id = f"msg_{now:013x}{index:08x}{uuid4().hex}"
            part_id = f"prt_{now:013x}{index:08x}{uuid4().hex}"
            part = {"id": part_id, "sessionID": session, "messageID": message_id}
            info = {"id": message_id, "sessionID": session, "time": {"created": now + index}}
            if isinstance(turn, Prompt):
                previous_user = message_id
                info.update({"role": "user", "agent": "build", "model": {"providerID": "", "modelID": ""}})
                part.update({"type": "text", "text": self._prompt(turn, workspace, system.skills)})
            else:
                info.update({"role": "assistant", "parentID": previous_user, "modelID": "", "providerID": "", "mode": "build", "agent": "build", "path": {"cwd": str(workspace), "root": str(workspace)}, "cost": 0, "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}})
                if isinstance(turn, Answer):
                    part.update({"type": "text", "text": turn.content})
                elif isinstance(turn, Reasoning):
                    if turn.state != ReasoningState.FULL or turn.content is None:
                        raise NotImplementedError("OpenCode only supports full reasoning with text")
                    part.update({"type": "reasoning", "text": turn.content, "time": {"start": now}})
                elif isinstance(turn, (ReadToolCall, WriteToolCall, EditToolCall, GrepToolCall, GlobToolCall, BashToolCall, WebFetchToolCall, SubagentToolCall)):
                    tool, state = self._standardToolState(turn, now)
                    part.update({"type": "tool", "callID": turn.call_id,
                                 "tool": tool, "state": state})
                elif isinstance(turn, CustomToolCall) and turn.harness_name == "opencode":
                    response = turn.response
                    state = deepcopy(response.get("state"))
                    if not isinstance(state, dict) or not OpenCodeContext._jsonEqual(state.get("input"), turn.request) or set(response) - {"state", "metadata", "extra"}:
                        raise NotImplementedError("OpenCode custom tool response is not replayable")
                    expected = {"completed": ToolStatus.SUCCEEDED, "error": ToolStatus.FAILED, "pending": ToolStatus.CANCELLED, "running": ToolStatus.CANCELLED}.get(state.get("status"))
                    if expected != turn.status or (turn.status == ToolStatus.FAILED and state.get("error") != turn.error):
                        raise NotImplementedError("OpenCode custom tool status is not replayable")
                    part.update({"type": "tool", "callID": turn.call_id, "tool": turn.name, "state": state})
                    if "metadata" in response:
                        part["metadata"] = deepcopy(response["metadata"])
                    if "extra" in response:
                        extra = response["extra"]
                        if not isinstance(extra, dict) or set(extra) & {"id", "sessionID", "messageID", "type", "callID", "tool", "state", "metadata"}:
                            raise NotImplementedError("OpenCode custom tool extras are not replayable")
                        part.update(deepcopy(extra))
                elif isinstance(turn, ToolCall):
                    raise NotImplementedError("OpenCode cannot replay this tool call losslessly")
                else:
                    raise NotImplementedError("Unsupported OpenCode turn")
            document["messages"].append({"info": info, "parts": [part]})
        message = None if current is None else self._prompt(current, workspace, system.skills)
        return OpenCodeContext(document, message, guidance, workspace)

    def deserialize(self, source):
        if not isinstance(source, OpenCodeContext):
            raise TypeError("Expected OpenCodeContext")
        turns = []
        for message in source.document["messages"]:
            if message["info"].get("role") != "assistant" or message["info"]["id"] in source.existing_ids:
                continue
            for part in message["parts"]:
                try:
                    if not isinstance(part, dict) or not isinstance(part.get("id"), str) or not part["id"]:
                        raise ValueError("Invalid OpenCode part identity")
                    key = (message["info"]["id"], part["id"])
                    if key in source.consumed:
                        continue
                    kind = part.get("type")
                    if kind in ("text", "reasoning"):
                        timing = part.get("time", {})
                        if not isinstance(timing, dict):
                            raise ValueError("Invalid OpenCode part time")
                        if "end" not in timing:
                            continue
                    if kind == "tool":
                        state = part.get("state")
                        if not isinstance(state, dict):
                            raise ValueError("Invalid OpenCode tool state")
                        if state.get("status") in ("pending", "running"):
                            continue
                    turn = self._translatePart(part)
                except (ValueError, TypeError, NotImplementedError):
                    if turns:
                        return turns
                    raise
                source.consumed.add(key)
                if turn is not None:
                    turns.append(turn)
        return turns

    def tokenUsage(self, context, unit):
        return None


class OpenCodeHarness(Harness):
    """Import a fresh session, run it, and export the resulting history."""

    def _run(self, execution, context, result, on_turn=None):
        model = self._cfg.model()
        options = self._cfg.harness.options
        agent = options.get("agent", "build")
        provider_id = model.provider if model else "opencode"
        model_id = model.name if model else "default"
        environment = self._cfg.env.runtime_env_vals()
        executable = OpenCodeHarnessFactory._executable(environment)
        if executable is None:
            return result.markFailed("OpenCode executable is unavailable")
        program = str(executable)
        for message in context.document["messages"]:
            info = message["info"]
            info["agent"] = agent
            if info["role"] == "user":
                info["model"] = {"providerID": provider_id, "modelID": model_id}
            else:
                info.update({"mode": agent, "providerID": provider_id, "modelID": model_id})
        raw_overlay = environment.get("OPENCODE_CONFIG_CONTENT", "{}")
        try:
            overlay = json.loads(raw_overlay)
            if not isinstance(overlay, dict):
                raise ValueError
            if model and self._cfg.provider_config.providers:
                provider = self._cfg.provider_config.require(model.provider)
                models = {item.name: item for item in provider.models}
                models[model.name] = model
                projected = {}
                for item in models.values():
                    entry = {"name": item.name}
                    limit = {}
                    if item.context_window is not None:
                        limit["context"] = item.context_window
                    if item.max_tokens is not None:
                        limit["output"] = item.max_tokens
                    if limit:
                        entry["limit"] = limit
                    effects = [effect for effect in item.effects if effect in {"none", "minimal", "low", "medium", "high", "xhigh"}]
                    if effects:
                        entry["variants"] = {effect: {"reasoningEffort": effect} for effect in effects}
                    projected[item.name] = entry
                overlay.setdefault("provider", {})[model.provider] = {
                    "npm": "@ai-sdk/openai" if model.api_format == ApiFormat.OPENAI else "@ai-sdk/openai-compatible",
                    "options": {"baseURL": provider.gateway, "apiKey": provider.api_key}, "models": projected}
            permissions = self._permissions(options.get("permissions", "deny"))
            overlay["permission"] = permissions
            overlay.setdefault("agent", {}).setdefault(agent, {})["permission"] = deepcopy(permissions)
            if options.get("promptMode", "append") == "replace":
                overlay.setdefault("agent", {}).setdefault(agent, {}).update({"mode": "primary", "prompt": context.system})
            else:
                # The system value is delivered through a temporary file below.
                pass
        except (ValueError, TypeError, AttributeError):
            return result.markFailed("Invalid OpenCode configuration overlay")
        cache_root = (self._cfg.env.home_cache / "opencode").absolute()
        private_cache = self._cfg.env.mode == "sandbox"
        if private_cache:
            caches = [path for path in self._cfg.env.owned_paths
                      if path.parent.name == "opencode" and path.name.startswith("agent-")]
            if len(caches) != 1:
                return result.markFailed("OpenCode sandbox requires one private cache grant")
            cache = caches[0]
        else:
            cache = cache_root
        run_dir = None
        try:
            if any(path.is_symlink() for path in (cache, *cache.parents)):
                return result.markFailed("OpenCode cache requires a non-symlink directory")
            if private_cache and not cache.exists():
                cache.mkdir(parents=True, mode=0o700)
            elif not private_cache:
                cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            if any(path.is_symlink() for path in (cache, *cache.parents)) or not cache.is_dir():
                return result.markFailed("OpenCode cache requires a non-symlink directory")
            if private_cache and any(cache.iterdir()):
                return result.markFailed("OpenCode private cache contains stale run data")
            run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=cache))
            env = {}
            if private_cache:
                for key, name in (("HOME", "home"), ("XDG_CONFIG_HOME", "config"),
                                  ("XDG_DATA_HOME", "data"), ("XDG_CACHE_HOME", "cache"),
                                  ("XDG_STATE_HOME", "state"), ("TMPDIR", "tmp")):
                    directory = run_dir / name
                    directory.mkdir(mode=0o700)
                    env[key] = str(directory)
            if options.get("promptMode", "append") == "append":
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=run_dir, prefix="opencode-guidance-", delete=False) as stream:
                    guidance_file = Path(stream.name)
                    stream.write(context.system)
                instructions = overlay.setdefault("instructions", [])
                if not isinstance(instructions, list) or any(not isinstance(item, str) for item in instructions):
                    return result.markFailed("Invalid OpenCode instructions")
                instructions.append(str(guidance_file))
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(overlay, ensure_ascii=False)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=run_dir, prefix="opencode-context-", suffix=".json", delete=False) as stream:
                filename = Path(stream.name)
                json.dump(context.document, stream, ensure_ascii=False)
            probe = execution.execute([program, "--version"], timeout=10, env=env)
            match = OpenCodeHarnessFactory._version.fullmatch((probe.stdout or probe.stderr).strip())
            if probe.status == "cancelled":
                return result.markCancelled()
            if probe.status == "timed_out":
                return result.markFailed("OpenCode version probe timed out after 10 seconds")
            if probe.status == "exited" and probe.returncode != 0:
                return result.markFailed(f"OpenCode version probe exited with code {probe.returncode}")
            if probe.status != "exited" or probe.returncode != 0 or match is None or tuple(map(int, match.groups())) < (1, 19, 4):
                return result.markFailed("OpenCode version probe failed")
            imported = execution.execute([program, "import", str(filename)], timeout=30, env=env)
            if imported.status == "cancelled":
                return result.markCancelled()
            if imported.status != "exited" or imported.returncode != 0 or imported.stdout.strip() != f"Imported session: {context.session_id}":
                return result.markFailed("OpenCode session import failed")
            command = [program, "run", "--format", "json", "--thinking", "--dir", str(context.workspace), "--session", context.session_id]
            if "agent" in options or options.get("promptMode") == "replace":
                command.extend(["--agent", agent])
            if model:
                command.extend(["--model", f"{model.provider}/{model.name}"])
                if model.effect:
                    command.extend(["--variant", model.effect])
            command.append(context.message)
            def emit():
                while True:
                    turns = self.serializer.deserialize(context)
                    if not turns:
                        break
                    for turn in turns:
                        if isinstance(turn, Answer):
                            result.appendText(turn.content)
                        if on_turn is not None:
                            on_turn(turn)

            def receive(line):
                if not line.strip():
                    return
                try:
                    context.readEvent(line)
                    emit()
                except (ValueError, TypeError, NotImplementedError):
                    context.event_error = True

            run = execution.execute(command, env=env, on_stdout=receive)
            if run.status == "cancelled":
                return result.markCancelled()
            exported = execution.execute([program, "export", context.session_id], timeout=30, env=env)
            if exported.status == "cancelled":
                return result.markCancelled()
            export_error = exported.status != "exited" or exported.returncode != 0
            if not export_error:
                try:
                    context.readExport(json.loads(exported.stdout))
                except (ValueError, TypeError, NotImplementedError):
                    export_error = True
                try:
                    emit()
                except (ValueError, TypeError, NotImplementedError):
                    export_error = True
            messages = [item for item in context.document["messages"] if item["info"].get("role") == "assistant" and item["info"]["id"] not in context.existing_ids]
            finish = messages[-1]["info"].get("finish") if messages else None
            if run.status != "exited" or run.returncode != 0 or context.event_error or export_error or finish != "stop":
                return result.markFailed("OpenCode run or session did not finish successfully")
            return result.markSucceeded()
        finally:
            if run_dir is not None:
                try:
                    shutil.rmtree(run_dir)
                except OSError as error:
                    try:
                        warnings.warn(f"Failed to remove OpenCode run directory: {error}", ResourceWarning)
                    except Warning:
                        pass
        return result

    @classmethod
    def _permissions(cls, value):
        if isinstance(value, Mapping):
            result = {"*": "deny"}
            result.update({key: cls._permissions(item) for key, item in value.items()})
            return result
        if value not in ("allow", "deny"):
            raise ValueError("Invalid non-interactive permission")
        return value


class OpenCodeHarnessFactory(HarnessFactory):
    """Create the OpenCode product family."""

    name = "opencode"
    _version = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

    @classmethod
    def default(cls, builder):
        env = dict(os.environ) if builder.env.mode() == "host" else {}
        env.update(builder.env.env_vals())
        has_explicit = "OPENCODE_CONFIG" in env
        explicit = env.get("OPENCODE_CONFIG")
        if has_explicit:
            if not isinstance(explicit, str) or not explicit.strip():
                raise ValueError("OpenCode explicit configuration path is invalid")
            path = Path(explicit)
        else:
            xdg = env.get("XDG_CONFIG_HOME")
            candidates = ([Path(xdg) / "opencode" / "opencode.json"] if xdg else [])
            home = env.get("HOME")
            if home:
                candidates.append(Path(home) / ".config" / "opencode" / "opencode.json")
            path = next((candidate for candidate in candidates if candidate.exists()), None)

        options = {"permissions": "deny"}
        if path is None:
            warnings.warn("OpenCode configuration was not found; permissions default to deny", stacklevel=2)

        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = value
            return result

        def invalidConstant(value):
            raise ValueError("invalid JSON constant")

        document = {}
        if path is not None:
            try:
                if not path.is_file():
                    raise ValueError("not a regular file")
                document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=pairs,
                                      parse_constant=invalidConstant)
                if not isinstance(document, dict):
                    raise ValueError("not an object")
            except (OSError, UnicodeError, ValueError):
                raise ValueError("OpenCode configuration is not a readable valid JSON object") from None

        agent = document.get("agent")
        if isinstance(agent, str) and agent.strip():
            options["agent"] = agent

        def safePermissions(value):
            if isinstance(value, dict):
                if any(not isinstance(key, str) or not key for key in value):
                    raise ValueError("invalid permission key")
                return {key: safePermissions(item) for key, item in value.items()}
            if value == "ask":
                warnings.warn("OpenCode ask permission was changed to deny", stacklevel=2)
                return "deny"
            if value in ("allow", "deny"):
                return value
            raise ValueError("invalid permission")

        if "permission" in document:
            try:
                options["permissions"] = safePermissions(document["permission"])
            except ValueError:
                warnings.warn("Invalid OpenCode permission; permissions default to deny", stacklevel=2)

        model = document.get("model")
        selected = None
        if model is None and path is not None:
            warnings.warn("OpenCode configuration does not declare a default model", stacklevel=2)
        elif model is not None:
            if builder.env.mode() == "sandbox":
                warnings.warn(
                    "OpenCode model discovery is skipped during sandbox configuration",
                    stacklevel=2,
                )
            else:
                variant = document.get("variant")
                if isinstance(model, str) and "/" in model and (variant is None or isinstance(variant, str)):
                    provider, name = model.split("/", 1)
                    try:
                        discovery_env = dict(env)
                        discovery_env["OPENCODE_CONFIG"] = str(path)
                        selected = next((item for item in cls._providedModelList(discovery_env)
                                         if item.provider == provider and item.name == name), None)
                        if selected is not None and variant is not None:
                            selected = selected.selectEffect(variant)
                    except (ValueError, TypeError, RuntimeError, OSError):
                        selected = None
                if selected is None:
                    warnings.warn("OpenCode default model or variant could not be matched", stacklevel=2)
        builder.provider.providers({})
        builder.harness.name(cls.name)
        builder.model(selected)
        builder.harness.options(options)

    @staticmethod
    def _executable(env_vals):
        found = shutil.which("opencode", path=env_vals.get("PATH", ""))
        if found is None:
            return None
        path = Path(found)
        return path if path.is_file() and os.access(path, os.X_OK) else None

    @classmethod
    def validate(cls, builder):
        """Require an executable OpenCode on PATH and valid static configuration.

        Host mode verifies OpenCode >= 1.19.4 with a bounded probe during
        validation. Sandbox mode defers that probe to each Harness run, where
        it executes through the configured Execution boundary.

        A provider map requires a selected model with matching provider and API
        format; without providers OpenCode may use its native configuration.
        Options are agent (nonempty text), promptMode (append or replace), and
        permissions (allow/deny or recursively nested native objects).
        With an explicit provider, selected effects must be one of none,
        minimal, low, medium, high or xhigh so the overlay can rebuild them as
        reasoningEffort. Without providers, OpenCode resolves the selected
        effect from its native catalog and receives it through --variant.
        Environment PATH selects the executable; OPENCODE_CONFIG and
        OPENCODE_DB identify explicit native resources.
        """
        options = builder.harness.options()
        provided = ["harness.options"] if options else []
        invalid = []
        if set(options) - {"agent", "promptMode", "permissions"}:
            invalid.append("harness.options")
        if "agent" in options and (not isinstance(options["agent"], str) or not options["agent"].strip()):
            invalid.append("harness.options.agent")
        if "promptMode" in options and options["promptMode"] not in ("append", "replace"):
            invalid.append("harness.options.promptMode")
        def permissions(value):
            if isinstance(value, str):
                return value in ("allow", "deny")
            return isinstance(value, Mapping) and all(isinstance(k, str) and bool(k) and permissions(v) for k, v in value.items())
        if "permissions" in options and not permissions(options["permissions"]):
            invalid.append("harness.options.permissions")
        providers = builder.provider.providers()
        model = builder.model()
        if providers:
            provided.append("provider.providers")
        if model is not None:
            provided.append("model")
        if providers and model is None:
            invalid.append("model")
        elif providers and (model.provider not in providers or providers[model.provider].api_format != model.api_format):
            invalid.extend(("model.provider", "model.api_format"))
        if model is not None and model.effect is not None and providers:
            if model.effect not in {"none", "minimal", "low", "medium", "high", "xhigh"}:
                invalid.append("model.effect")
        env = builder.env.env_vals()
        environment = dict(os.environ) if builder.env.mode() == "host" else {}
        environment.update(env)
        executable = cls._executable(environment)
        if executable is None:
            invalid.append("opencode executable")
        else:
            provided.append("opencode executable")
            if builder.env.mode() == "host":
                try:
                    probe = subprocess.run([str(executable), "--version"], capture_output=True, text=True,
                                           timeout=10, env=environment, check=False)
                    match = cls._version.fullmatch((probe.stdout or probe.stderr).strip())
                    if probe.returncode or match is None or tuple(map(int, match.groups())) < (1, 19, 4):
                        invalid.append("opencode version")
                    else:
                        provided.append("opencode version")
                except (OSError, subprocess.SubprocessError):
                    invalid.append("opencode version")
        if invalid:
            raise ValueError(f"OpenCode configuration: provided fields {sorted(provided)}; missing or invalid fields {sorted(set(invalid))}")

    @classmethod
    def getProvidedModelList(cls):
        return cls._providedModelList(dict(os.environ))

    @classmethod
    def _providedModelList(cls, env_vals):
        executable = cls._executable(env_vals)
        if executable is None:
            raise RuntimeError("OpenCode model discovery failed")
        try:
            process = subprocess.run([str(executable), "models", "--verbose"], capture_output=True,
                                     text=True, timeout=30, check=False, env=dict(env_vals))
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("OpenCode model discovery failed") from None
        if process.returncode:
            raise RuntimeError("OpenCode model discovery failed")
        text = process.stdout
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError("duplicate JSON key")
                result[key] = value
            return result

        def invalidConstant(value):
            raise ValueError("invalid JSON constant")

        decoder = json.JSONDecoder(object_pairs_hook=pairs, parse_constant=invalidConstant)
        models = []
        seen = set()
        index = 0
        while index < len(text):
            while index < len(text) and text[index].isspace():
                index += 1
            if index == len(text):
                break
            newline = text.find("\n", index)
            if newline < 0:
                raise ValueError("Invalid OpenCode model listing identity")
            identity = text[index:newline].strip()
            if "/" not in identity:
                raise ValueError("Invalid OpenCode model listing identity")
            provider, name = identity.split("/", 1)
            if not provider or not name or (provider, name) in seen:
                raise ValueError("Invalid or duplicate OpenCode model identity")
            seen.add((provider, name))
            index = newline + 1
            while index < len(text) and text[index].isspace():
                index += 1
            try:
                value, index = decoder.raw_decode(text, index)
            except ValueError:
                raise ValueError("Invalid OpenCode model listing metadata") from None
            if not isinstance(value, dict) or value.get("providerID") != provider or value.get("id") != name:
                raise ValueError("Invalid OpenCode model metadata")
            api = value.get("api")
            if not isinstance(api, dict) or not isinstance(api.get("npm"), str) or not api["npm"]:
                raise ValueError("Invalid OpenCode model metadata")
            npm = api.get("npm")
            if npm == "@ai-sdk/openai":
                api_format = ApiFormat.OPENAI
            elif npm == "@ai-sdk/openai-compatible":
                api_format = ApiFormat.OPENAI_COMPATIBLE
            else:
                continue
            limits, variants = value.get("limit"), value.get("variants", {})
            if not isinstance(limits, dict) or not isinstance(variants, dict):
                raise ValueError("Invalid OpenCode model metadata")
            if any(type(limits.get(key)) is not int or limits[key] <= 0 for key in ("context", "output")) or any(not isinstance(key, str) or not key or not isinstance(item, dict) for key, item in variants.items()):
                raise ValueError("Invalid OpenCode model limits or variants")
            models.append(ModelSpec(provider, api_format, name, tuple(variants), None, limits["context"], limits["output"]))
        return tuple(models)

    @classmethod
    def getHarnessOptions(cls):
        return {"permissions": {"bash": "allow"}}

    @classmethod
    def getRequiredPaths(cls, env_vals, home_cache):
        found = cls._executable(env_vals)
        if found is None:
            raise FileNotFoundError("OpenCode executable is unavailable")
        paths = list(cls._getPosixRuntimePaths(found))
        if env_vals.get("OPENCODE_CONFIG"):
            path = Path(env_vals["OPENCODE_CONFIG"])
            if not path.is_file():
                raise ValueError("OPENCODE_CONFIG must identify a regular file")
            paths.append(RequiredPath(path))
            paths.append(RequiredPath(path.resolve()))
        db = env_vals.get("OPENCODE_DB")
        if db and db != ":memory:":
            path = Path(db)
            parent = path.parent
            if not parent.is_dir() or any(p.is_symlink() for p in (parent, *parent.parents)):
                raise ValueError("OPENCODE_DB requires a non-symlink state directory")
            allowed = {path.name, *(path.name + suffix for suffix in ("-wal", "-shm", "-journal"))}
            for entry in parent.iterdir():
                if entry.name not in allowed or entry.is_symlink() or not stat.S_ISREG(entry.lstat().st_mode):
                    raise ValueError("OPENCODE_DB state directory contains an undeclared resource")
            paths.append(RequiredPath(parent, True))
        root = Path(home_cache).absolute() / "opencode"
        cache = root / f"agent-{uuid4().hex}"
        while cache.exists() or cache.is_symlink():
            cache = root / f"agent-{uuid4().hex}"
        paths.append(RequiredPath(cache, True, True))
        return tuple(dict.fromkeys(paths))

    @classmethod
    def createHarness(cls, config):
        return OpenCodeHarness(config, OpenCodeSerializer())
