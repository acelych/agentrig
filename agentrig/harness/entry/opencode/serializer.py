"""OpenCode context boundary and serialization."""

from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import re
import time
from uuid import uuid4

from ...serializer import HarnessContext, HarnessSerializer
from ....utils.context import (
    Answer, BashToolCall, CustomToolCall, EditToolCall, GrepToolCall, GlobToolCall, Prompt,
    ReadToolCall, Reasoning, ReasoningState, SubagentToolCall, ToolCall,
    WebFetchToolCall, WriteToolCall,
)
from ....utils.misc import Json, Status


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
                    self.mergePart(existing, part)
            if identifier not in self.existing_ids:
                existing["info"].update(deepcopy(info))
        if not self.consumed.issubset(exported_parts):
            raise ValueError("OpenCode export omitted a consumed part")

    def mergePart(self, message, part):
        if not isinstance(part, dict) or not isinstance(part.get("id"), str) or not part["id"]:
            raise ValueError("Invalid OpenCode part identity")
        for index, old in enumerate(message["parts"]):
            if old.get("id") == part["id"]:
                if (message["info"]["id"], part["id"]) in self.consumed:
                    if not self.jsonEqual(old, part):
                        raise ValueError("OpenCode consumed part differs from its previous value")
                    return
                message["parts"][index] = deepcopy(part)
                return
        message["parts"].append(deepcopy(part))

    @classmethod
    def jsonEqual(cls, left, right):
        if isinstance(left, dict) and isinstance(right, dict):
            return left.keys() == right.keys() and all(cls.jsonEqual(left[k], right[k]) for k in left)
        if isinstance(left, list) and isinstance(right, list):
            return len(left) == len(right) and all(cls.jsonEqual(a, b) for a, b in zip(left, right))
        if type(left) in (int, float) and type(right) in (int, float):
            return left == right
        return type(left) is type(right) and left == right

    def readEvent(self, line):
        event = Json.loads(line)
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
        self.mergePart(message, part)


class OpenCodeSerializer(HarnessSerializer):
    """Stateless projection and incremental translation of OpenCode sessions."""

    @classmethod
    def standardToolState(cls, turn, now):
        def grepOutput(value):
            if not value.matches:
                return "No files found"
            rows = [f"Found {len(value.matches)} matches"
                    + (" (more matches available)" if value.truncated else "")]
            current = None
            for match in value.matches:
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
            if value.truncated:
                rows.extend(("", "(Results truncated. Consider using a more specific path or pattern.)"))
            return "\n".join(rows)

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
            output, title = grepOutput(turn), turn.pattern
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
        if turn.status is Status.SUCCEEDED:
            return tool, {"status": "completed", "input": request,
                          "output": output, "title": title,
                          "metadata": metadata,
                          "time": {"start": now, "end": now}}
        if turn.status is Status.FAILED:
            if turn.error is None or not empty_result:
                raise NotImplementedError("OpenCode cannot replay this failed tool call losslessly")
            return tool, {"status": "error", "input": request,
                          "error": turn.error,
                          "time": {"start": now, "end": now}}
        raise NotImplementedError("OpenCode cannot replay this tool status losslessly")

    @classmethod
    def standardToolCall(cls, part, status, error):
        def grepMatches(output):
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
                    matches.append({"path": path, "line": int(found.group(1)),
                                    "text": found.group(2)})
                elif line.endswith(":") and not line.startswith(" "):
                    path = line[:-1]
                elif line == "(Results truncated. Consider using a more specific path or pattern.)":
                    continue
                else:
                    return None
            count = int(lines[0].split()[1])
            return tuple(matches) if len(matches) == count else None

        def editLine(diff, before, after):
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
                header = re.match(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", lines[index])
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
            return line if removed == expected_before and added == expected_after else None

        def candidate(value):
            state = value["state"]
            request = state["input"]
            call_id = value["callID"]
            try:
                metadata = state.get("metadata", {})
                output = state.get("output", "") if status is Status.SUCCEEDED else ""
                if value["tool"] == "write" and set(request) == {"filePath", "content"}:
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
                if value["tool"] == "glob" and set(request) <= {"pattern", "path"}:
                    if (not isinstance(output, str) or not isinstance(metadata, dict)
                            or set(metadata) - {"truncated"}):
                        return None
                    truncated = metadata.get("truncated", False)
                    matches = () if output == "No files found" or not output else tuple(output.splitlines())
                    return GlobToolCall(call_id, status, request["pattern"], request.get("path"), matches, truncated, error)
                if value["tool"] == "webfetch" and set(request) <= {"url", "format", "timeout"}:
                    if ("timeout" in request or not isinstance(metadata, dict)
                            or set(metadata) - {"truncated"}):
                        return None
                    title = state.get("title")
                    prefix = request["url"] + " ("
                    content_type = (title[len(prefix):-1]
                                    if isinstance(title, str) and title.startswith(prefix)
                                    and title.endswith(")") else None)
                    return WebFetchToolCall(call_id, status, request["url"], request.get("format"),
                                            output, content_type, metadata.get("truncated", False), error)
                if value["tool"] == "task" and set(request) == {"subagent_type", "description", "prompt"}:
                    if (not isinstance(metadata, dict)
                            or set(metadata) - {"parentSessionId", "sessionId", "model", "truncated"}):
                        return None
                    truncated = metadata.get("truncated", False)
                    if type(truncated) is not bool or truncated:
                        return None
                    return SubagentToolCall(call_id, status, request["subagent_type"], request["description"],
                                            request["prompt"], output, metadata.get("sessionId"), error)
                if value["tool"] == "read":
                    if (set(request) - {"filePath", "offset", "limit"}
                            or not isinstance(request.get("filePath"), str) or not request["filePath"]):
                        return None
                    for name in ("offset", "limit"):
                        number = request.get(name)
                        if number is not None and (type(number) is not int or number < 0):
                            return None
                    if status is Status.SUCCEEDED:
                        metadata = state.get("metadata")
                        if (not isinstance(state.get("output"), str) or not isinstance(metadata, dict)
                                or set(metadata) - {"truncated"}
                                or type(metadata.get("truncated")) is not bool):
                            return None
                        content, truncated = state["output"], metadata["truncated"]
                    else:
                        content, truncated = "", False
                    return ReadToolCall(call_id, status, request["filePath"], content, truncated,
                                        request.get("offset"), request.get("limit"), error)
                if value["tool"] == "edit":
                    if (set(request) - {"filePath", "oldString", "newString", "replaceAll"}
                            or any(not isinstance(request.get(name), str)
                                   for name in ("filePath", "oldString", "newString"))
                            or not request["filePath"] or request.get("replaceAll", False) is not False
                            or status is not Status.SUCCEEDED
                            or state.get("output") != "Edit applied successfully."):
                        return None
                    metadata = state.get("metadata")
                    if not isinstance(metadata, dict) or set(metadata) - {"diff", "diagnostics"}:
                        return None
                    line = editLine(metadata.get("diff"), request["oldString"], request["newString"])
                    if line is None:
                        return None
                    return EditToolCall(call_id, status, request["filePath"], line,
                                        request["oldString"], request["newString"], error)
                if value["tool"] == "grep":
                    if (set(request) - {"pattern", "path", "include"}
                            or not isinstance(request.get("pattern"), str)
                            or (request.get("path") is not None and not isinstance(request["path"], str))
                            or (request.get("include") is not None and not isinstance(request["include"], str))):
                        return None
                    if status is Status.SUCCEEDED:
                        metadata = state.get("metadata")
                        if not isinstance(state.get("output"), str):
                            return None
                        matches = grepMatches(state.get("output"))
                        if (matches is None or not isinstance(metadata, dict)
                                or set(metadata) - {"matches", "truncated"}
                                or type(metadata.get("truncated")) is not bool):
                            return None
                        truncated = metadata["truncated"]
                    else:
                        matches, truncated = (), False
                    return GrepToolCall(call_id, status, request["pattern"], matches, truncated,
                                        request.get("path"), request.get("include"), error)
                if value["tool"] == "bash":
                    if (set(request) - {"command", "timeout", "workdir"}
                            or not isinstance(request.get("command"), str) or "timeout" in request
                            or (request.get("workdir") is not None and not isinstance(request["workdir"], str))):
                        return None
                    if status is Status.SUCCEEDED:
                        metadata = state.get("metadata")
                        if (not isinstance(state.get("output"), str) or not isinstance(metadata, dict)
                                or set(metadata) - {"output", "exit", "truncated"}
                                or ("output" in metadata and metadata["output"] != state["output"])
                                or type(metadata.get("truncated")) is not bool or metadata["truncated"]
                                or (metadata.get("exit") is not None and type(metadata["exit"]) is not int)):
                            return None
                        stdout, exit_code = state["output"], metadata.get("exit")
                    else:
                        stdout, exit_code = "", None
                    return BashToolCall(call_id, status, request["command"], stdout, "",
                                        request.get("workdir"), None, exit_code, error)
            except (KeyError, TypeError, ValueError):
                return None
            return None

        if not isinstance(part, dict) or set(part) - {
            "id", "sessionID", "messageID", "type", "tool", "callID", "state",
        }:
            return None
        state = part.get("state")
        if not isinstance(state, dict) or set(state) - {
            "status", "input", "output", "title", "metadata", "time", "error", "raw",
        }:
            return None
        allowed_metadata = {
            "write": {"diagnostics", "filepath", "exists", "truncated"},
            "glob": {"truncated"}, "webfetch": {"truncated"},
            "task": {"parentSessionId", "sessionId", "model", "truncated"},
            "read": {"truncated"}, "edit": {"diff", "diagnostics"},
            "grep": {"matches", "truncated"},
            "bash": {"output", "exit", "truncated"},
        }.get(part.get("tool"))
        metadata = state.get("metadata")
        if (allowed_metadata is None or (metadata is not None and (
                not isinstance(metadata, dict) or set(metadata) - allowed_metadata))):
            return None
        if status is not Status.SUCCEEDED and state.get("output") not in (None, ""):
            return None
        if status is not Status.SUCCEEDED and isinstance(metadata, dict):
            if part["tool"] in {"write", "glob", "webfetch", "task", "read", "grep"} and metadata.get("truncated") is True:
                return None
            if part["tool"] == "grep" and metadata.get("matches") not in (None, 0):
                return None
            if part["tool"] == "bash" and (metadata.get("output") not in (None, "")
                    or metadata.get("exit") is not None or metadata.get("truncated") is True):
                return None
        turn = candidate(part)
        if turn is None:
            return None
        try:
            tool, projected = cls.standardToolState(turn, 0)
            roundtrip = candidate({"tool": tool, "callID": turn.call_id, "state": projected})
        except (ValueError, TypeError, NotImplementedError):
            return None
        if tool != part["tool"] or roundtrip is None:
            return None
        expected = turn.toJson()
        actual = roundtrip.toJson()
        actual["id"] = expected["id"]
        return turn if actual == expected else None

    def serialize(self, context, workspace):
        context.validate()
        workspace = Path(workspace)
        system = context.persist.system
        project = context.persist.project

        def prompt(turn):
            files = [
                json.dumps({"path": str(path), "content": self._readFile(path, workspace)}, ensure_ascii=False)
                for path in turn.files
            ]
            selected = self._resolveSkills(system.skills, workspace, turn.skills)
            return turn.content + ("\n\nOpenCode context files (JSON):\n" + "\n".join(files) if files else "") + ("\n\nReferenced skills (JSON):\n" + json.dumps(selected, ensure_ascii=False) if selected else "")

        files = [{"path": str(path), "content": self._readFile(path, workspace)}
                 for path in project.files]
        skills = self._resolveSkills(system.skills, workspace)
        guidance = json.dumps({"meta": system.meta, "tools": system.tools, "texts": project.texts,
                               "files": files, "skills": skills}, ensure_ascii=False)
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
                part.update({"type": "text", "text": prompt(turn)})
            else:
                info.update({"role": "assistant", "parentID": previous_user, "modelID": "", "providerID": "", "mode": "build", "agent": "build", "path": {"cwd": str(workspace), "root": str(workspace)}, "cost": 0, "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}})
                if isinstance(turn, Answer):
                    part.update({"type": "text", "text": turn.content})
                elif isinstance(turn, Reasoning):
                    if turn.state != ReasoningState.FULL or turn.content is None:
                        raise NotImplementedError("OpenCode only supports full reasoning with text")
                    part.update({"type": "reasoning", "text": turn.content, "time": {"start": now}})
                elif isinstance(turn, (ReadToolCall, WriteToolCall, EditToolCall, GrepToolCall, GlobToolCall, BashToolCall, WebFetchToolCall, SubagentToolCall)):
                    tool, state = self.standardToolState(turn, now)
                    part.update({"type": "tool", "callID": turn.call_id,
                                 "tool": tool, "state": state})
                    restored = self.standardToolCall(part, turn.status, state.get("error"))
                    if restored is None:
                        raise NotImplementedError("OpenCode cannot replay this tool call losslessly")
                    expected = turn.toJson()
                    actual = restored.toJson()
                    actual["id"] = expected["id"]
                    if isinstance(turn, BashToolCall) and expected["input"] == "":
                        expected["input"] = None
                    if not OpenCodeContext.jsonEqual(actual, expected):
                        raise NotImplementedError("OpenCode cannot replay this tool call losslessly")
                elif isinstance(turn, CustomToolCall) and turn.harness_name == "opencode":
                    response = turn.response
                    state = deepcopy(response.get("state"))
                    if not isinstance(state, dict) or not OpenCodeContext.jsonEqual(state.get("input"), turn.request) or set(response) - {"state", "metadata", "extra"}:
                        raise NotImplementedError("OpenCode custom tool response is not replayable")
                    wire_status = state.get("status")
                    expected = {"completed": Status.SUCCEEDED, "error": Status.FAILED}.get(wire_status) if isinstance(wire_status, str) else None
                    if (expected is not turn.status or (expected is Status.FAILED
                            and (not state.get("error") or state["error"] != turn.error))):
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
        message = None if current is None else prompt(current)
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
                    if not isinstance(kind, str):
                        raise ValueError("Invalid OpenCode part")
                    if kind in ("text", "reasoning"):
                        if not isinstance(part.get("text"), str):
                            raise ValueError("Invalid OpenCode text part")
                        turn = (Answer(part["text"]) if kind == "text"
                                else Reasoning(ReasoningState.FULL, part["text"]))
                    elif kind == "tool":
                        if (not isinstance(state.get("input"), dict)
                                or not isinstance(part.get("tool"), str) or not part["tool"]
                                or not isinstance(part.get("callID"), str) or not part["callID"]):
                            raise ValueError("Invalid OpenCode tool part")
                        status = {"completed": Status.SUCCEEDED, "error": Status.FAILED}.get(state.get("status"))
                        if status is None:
                            raise ValueError("Invalid OpenCode tool state")
                        error = state.get("error") if status is Status.FAILED else None
                        if status is Status.FAILED and (not isinstance(error, str) or not error):
                            raise ValueError("Invalid OpenCode tool error")
                        turn = self.standardToolCall(part, status, error)
                        if turn is None:
                            response = {"state": deepcopy(state)}
                            if "metadata" in part:
                                response["metadata"] = deepcopy(part["metadata"])
                            extra = {key: value for key, value in part.items()
                                     if key not in {"id", "sessionID", "messageID", "type",
                                                    "tool", "callID", "state", "metadata"}}
                            if extra:
                                response["extra"] = deepcopy(extra)
                            turn = CustomToolCall(part["callID"], status, "opencode",
                                                  part["tool"], state["input"], response, error)
                    elif kind in ("step-start", "step-finish", "snapshot", "patch"):
                        turn = None
                    else:
                        raise NotImplementedError("Unsupported OpenCode part")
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
