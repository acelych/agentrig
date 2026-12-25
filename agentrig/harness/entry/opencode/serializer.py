"""OpenCode context boundary and serialization."""

from __future__ import annotations

import base64
from copy import deepcopy
import json
from pathlib import Path
import re
import time
from uuid import uuid4

from ...serializer import HarnessContext, HarnessSerializer
from ....utils.context import (
    AgentContext, Answer, BashToolCall, Compaction, CustomToolCall, EditToolCall, GrepToolCall, GlobToolCall, Prompt,
    PersistContext, ReadToolCall, Reasoning, ReasoningState, SkillToolCall, SubagentToolCall, ToolCall,
    WebFetchToolCall, WriteToolCall,
)
from ....utils.misc import File, Json, Status


class OpenCodeContext(HarnessContext):
    """Private import document and the turns obtained from this run's export."""

    def __init__(self, document, message, system, workspace, *, prompt_id=None, message_turn_ids=None):
        self.document = document
        self.message = message
        self.system = system
        self.workspace = workspace
        self.session_id = document["info"]["id"]
        self.event_error = False
        self.prompt_id = prompt_id
        self.message_turn_ids = {} if message_turn_ids is None else message_turn_ids
        self.export_ready = message_turn_ids is None and message is None
        self.observed_parts = {}
        self.token_usage: int | None = None

    def recordTokenUsage(self, tokens) -> bool:
        if not isinstance(tokens, dict):
            return False
        total = tokens.get("total")
        if type(total) is int and total >= 0:
            count = total
        else:
            inp = tokens.get("input")
            out = tokens.get("output")
            if not (type(inp) is int and inp >= 0 and type(out) is int and out >= 0):
                return False
            cache = tokens.get("cache")
            cached = 0
            if isinstance(cache, dict):
                read = cache.get("read")
                write = cache.get("write")
                if type(read) is int and read >= 0:
                    cached += read
                if type(write) is int and write >= 0:
                    cached += write
            count = inp + out + cached
            if count <= 0:
                return False
        if count == 0 and self.token_usage is not None and self.token_usage > 0:
            return True
        self.token_usage = count
        return True

    def readExport(self, document):
        if not isinstance(document, dict) or not isinstance(document.get("info"), dict) or document["info"].get("id") != self.session_id or not isinstance(document.get("messages"), list):
            raise ValueError("Invalid OpenCode export session")
        imported = [item for item in self.document["messages"] if item["info"]["id"] in self.message_turn_ids]
        messages = document["messages"]
        if len(messages) < len(imported):
            raise ValueError("OpenCode export omitted imported messages")
        for old, actual in zip(imported, messages):
            if not isinstance(actual, dict) or not isinstance(actual.get("info"), dict):
                raise ValueError("Invalid OpenCode imported message")
            fields = ("id", "sessionID", "role", "parentID", "summary", "finish", "error",
                      "model", "modelID", "providerID", "variant", "system", "tools", "format")
            if any(not self.jsonEqual(old["info"].get(key), actual["info"].get(key)) for key in fields):
                raise ValueError("OpenCode export changed imported message semantics")
            if not self.jsonEqual(old["parts"], actual.get("parts")):
                raise ValueError("OpenCode export changed imported parts")
        self.document = deepcopy(document)
        self.export_ready = True

    def mergePart(self, message, part):
        if not isinstance(part, dict) or not isinstance(part.get("id"), str) or not part["id"]:
            raise ValueError("Invalid OpenCode part identity")
        key = (message, part["id"])
        if key in self.observed_parts:
            if not self.jsonEqual(self.observed_parts[key], part):
                raise ValueError("OpenCode observed conflicting values for one part")
            return
        self.observed_parts[key] = deepcopy(part)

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
        if part["type"] in ("text", "reasoning") and not isinstance(part.get("text"), str):
            raise ValueError("Invalid OpenCode event text")
        if self.export_ready or part["messageID"] in self.message_turn_ids:
            raise ValueError("OpenCode event is not for a new message")
        self.mergePart(part["messageID"], part)
        if part["type"] == "step-finish":
            self.recordTokenUsage(part.get("tokens"))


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
            if turn.requested_session_id is not None:
                request["task_id"] = turn.requested_session_id
            output, title = turn.output, turn.description
            metadata = {} if turn.session_id is None else {"sessionId": turn.session_id}
            empty_result = not output
        elif isinstance(turn, SkillToolCall):
            tool = "skill"
            request = {"name": turn.name}
            output, title = turn.output, f"Loaded skill: {turn.name}"
            metadata = {"name": turn.name}
            if turn.directory is not None:
                metadata["dir"] = str(turn.directory)
            empty_result = not turn.output and turn.directory is None
        elif isinstance(turn, ReadToolCall):
            tool = "read"
            request = {"filePath": str(turn.path)}
            if turn.offset is not None:
                request["offset"] = turn.offset
            if turn.limit is not None:
                request["limit"] = turn.limit
            if isinstance(turn.content, list):
                if (turn.status is not Status.SUCCEEDED or turn.truncated or len(turn.content) != 2
                        or not isinstance(turn.content[0], str) or not isinstance(turn.content[1], File)):
                    raise NotImplementedError("OpenCode cannot replay this read attachment")
                output = turn.content[0]
            else:
                output = turn.content
            title = str(turn.path)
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
            state = {"status": "error", "input": request, "error": turn.error,
                     "time": {"start": now, "end": now}}
            if tool == "task" and metadata:
                state["metadata"] = metadata
            return tool, state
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
                if value["tool"] == "task":
                    if (set(request) - {"subagent_type", "description", "prompt", "task_id"}
                            or ("task_id" in request and not isinstance(request["task_id"], str))
                            or not isinstance(metadata, dict)
                            or set(metadata) - {"parentSessionId", "sessionId", "model", "truncated"}):
                        return None
                    truncated = metadata.get("truncated", False)
                    if type(truncated) is not bool or truncated:
                        return None
                    return SubagentToolCall(call_id, status, request["subagent_type"], request["description"],
                                            request["prompt"], output, metadata.get("sessionId"), error,
                                            requested_session_id=request.get("task_id"))
                if value["tool"] == "skill" and set(request) == {"name"}:
                    if (not isinstance(metadata, dict) or metadata.get("name", request["name"]) != request["name"]
                            or not isinstance(metadata.get("dir", ""), str)
                            or metadata.get("truncated", False) is not False):
                        return None
                    return SkillToolCall(call_id, status, request["name"], output,
                                         metadata.get("dir"), error)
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
            "skill": {"name", "dir", "truncated"},
            "read": {"truncated"}, "edit": {"diff", "diagnostics"},
            "grep": {"matches", "truncated"},
            "bash": {"output", "exit", "truncated"},
        }.get(part.get("tool"))
        metadata = state.get("metadata")
        if (allowed_metadata is None or (metadata is not None and (
                not isinstance(metadata, dict) or set(metadata) - allowed_metadata))):
            return None
        if part["tool"] == "task" and isinstance(metadata, dict):
            parent = part.get("sessionID")
            if metadata.get("parentSessionId", parent) != parent:
                return None
        if status is not Status.SUCCEEDED and state.get("output") not in (None, ""):
            return None
        if status is not Status.SUCCEEDED and isinstance(metadata, dict):
            if part["tool"] in {"write", "glob", "webfetch", "task", "read", "grep"} and metadata.get("truncated") is True:
                return None
            if part["tool"] == "task" and metadata.get("sessionId") is not None:
                # A standard failed task carries the child ID, but cannot replay extra values.
                timing = state.get("time", {})
                if (set(metadata) - {"sessionId", "parentSessionId", "truncated"}
                        or {"title", "raw"} & state.keys()
                        or not isinstance(timing, dict) or set(timing) - {"start", "end"}):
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
        if not isinstance(context, AgentContext):
            raise TypeError("Expected AgentContext")
        workspace = Path(workspace)
        persist = context.persist
        current = context.turns[-1] if context.turns and isinstance(context.turns[-1], Prompt) else None
        history = context.turns[:-1] if current is not None else context.turns
        positions = {turn.id: index for index, turn in enumerate(history)}
        prior_compaction = -1
        boundary = -1
        for index, turn in enumerate(history):
            if isinstance(turn, Compaction):
                boundary = positions[turn.replaces_through]
                if boundary < prior_compaction:
                    raise NotImplementedError("OpenCode cannot replay a tail containing a superseded summary")
                prior_compaction = index
        history = history[boundary + 1:]

        instructions = []
        for entry in persist.instructions:
            if isinstance(entry, str):
                instructions.append(entry)
                continue
            source = entry if entry.is_absolute() else workspace / entry
            if not source.is_file():
                raise ValueError(f"Context file is missing or not a regular file: {source}")
            text = source.read_text(encoding="utf-8")
            if text.startswith("%PDF-") or "\0" in text:
                raise ValueError(f"Context instruction must be UTF-8 text: {source}")
            instructions.append({"path": str(entry), "content": text})
        tools = [{key: value for key, value in tool.toJson().items() if value is not None}
                 for tool in persist.tools]
        skills = self._resolveSkills(persist.skills, workspace)
        guidance = persist.system
        if instructions or tools or skills:
            extra = json.dumps({"instructions": instructions, "tools": tools, "skills": skills}, ensure_ascii=False)
            guidance = f"{guidance}\n\n{extra}" if guidance is not None else extra
        session = "ses_" + uuid4().hex
        now = int(time.time() * 1000)
        document = {"info": {"id": session, "slug": uuid4().hex, "title": "Imported context", "version": "1.19.4", "time": {"created": now, "updated": now}}, "messages": []}
        previous_user = "msg_" + uuid4().hex
        unanchored_parent = previous_user
        message_turn_ids = {}

        def newMessage():
            index = len(document["messages"])
            created = now - 3 * len(history) + index
            message_id = f"msg_{now:013x}{index:08x}{uuid4().hex}"
            part_id = f"prt_{now:013x}{index:08x}{uuid4().hex}"
            part = {"id": part_id, "sessionID": session, "messageID": message_id}
            info = {"id": message_id, "sessionID": session, "time": {"created": created}}
            document["messages"].append({"info": info, "parts": [part]})
            return info, part

        def user(info):
            info.update({"role": "user", "agent": "build", "model": {"providerID": "", "modelID": ""}})
            return info["id"]

        def assistant(info, parent):
            info.update({"role": "assistant", "parentID": parent, "modelID": "", "providerID": "", "mode": "build", "agent": "build", "path": {"cwd": str(workspace), "root": str(workspace)}, "cost": 0, "tokens": {"input": 0, "output": 0, "reasoning": 0, "cache": {"read": 0, "write": 0}}})

        message = None
        for turn in history if current is None else [*history, current]:
            if isinstance(turn, Prompt):
                parts = []
                values = [turn.content] if isinstance(turn.content, str) else turn.content
                for value in values:
                    if isinstance(value, File):
                        content, file_format = value.read()
                        if file_format in ("image/png", "image/jpeg", "image/webp", "application/pdf"):
                            item = {"type": "file", "mime": file_format, "filename": value.path.name,
                                    "url": f"data:{file_format};base64,{content}"}
                            if turn is current:
                                if any(prior["type"] == "text" for prior in parts):
                                    raise NotImplementedError("OpenCode needs attachments before the current text")
                                item["path"] = str(value.path)
                            parts.append(item)
                            continue
                        value = json.dumps({"path": str(value.path), "content": content}, ensure_ascii=False)
                    elif isinstance(value, set):
                        selected = self._resolveSkills(persist.skills, workspace, value)
                        value = "Referenced skills (JSON):\n" + json.dumps(selected, ensure_ascii=False)
                    parts.append({"type": "text", "text": value})
                if turn is current:
                    files = [item for item in parts if item["type"] == "file"]
                    text = "\n\n".join(item["text"] for item in parts if item["type"] == "text")
                    if files and not text.strip():
                        raise NotImplementedError("OpenCode requires text after the current attachments")
                    message = [*files, {"type": "text", "text": text}] if files else text
                    break
            start = len(document["messages"])
            info, part = newMessage()
            if isinstance(turn, Compaction):
                marker = user(info)
                part.update({"type": "compaction", "auto": turn.continuation is not None})
                if start:
                    part["tail_start_id"] = document["messages"][0]["info"]["id"]
                    # A retained assistant may outlive its original user message.
                    # Anchor it to the imported pair; historical parent IDs are not model input.
                    for item in document["messages"][:start]:
                        if item["info"].get("parentID") == unanchored_parent:
                            item["info"]["parentID"] = marker
                summary, text = newMessage()
                assistant(summary, marker)
                created = summary["time"]["created"]
                summary["time"]["completed"] = created
                summary.update({"summary": True, "mode": "compaction", "agent": "compaction", "finish": "stop"})
                text.update({"type": "text", "text": turn.content, "time": {"start": created, "end": created}})
                previous_user = marker
                if turn.continuation is not None:
                    continuation, text = newMessage()
                    previous_user = user(continuation)
                    created = continuation["time"]["created"]
                    text.update({"type": "text", "text": turn.continuation, "synthetic": True,
                                 "metadata": {"compaction_continue": True},
                                 "time": {"start": created, "end": created}})
            elif isinstance(turn, Prompt):
                previous_user = user(info)
                document["messages"][-1]["parts"] = [
                    {**part, **content, "id": f"{part['id']}-{index}"}
                    for index, content in enumerate(parts)
                ]
            else:
                assistant(info, previous_user)
                if isinstance(turn, Answer):
                    part.update({"type": "text", "text": turn.content})
                elif isinstance(turn, Reasoning):
                    if turn.state != ReasoningState.FULL or turn.content is None:
                        raise NotImplementedError("OpenCode only supports full reasoning with text")
                    part.update({"type": "reasoning", "text": turn.content, "time": {"start": now}})
                elif isinstance(turn, ReadToolCall) and isinstance(turn.content, list):
                    tool, state = self.standardToolState(turn, now)
                    file = turn.content[1]
                    if (not file.path.is_relative_to(workspace.resolve())
                            or (workspace / turn.path).resolve() != file.path):
                        raise NotImplementedError("OpenCode cannot replay this read attachment")
                    encoded, mime = file.read()
                    if mime == "text/plain":
                        raise NotImplementedError("OpenCode read attachment changed to text")
                    state["attachments"] = [{"id": part["id"] + "-file", "sessionID": session,
                                             "messageID": info["id"], "type": "file", "mime": mime,
                                             "url": f"data:{mime};base64,{encoded}"}]
                    part.update(type="tool", callID=turn.call_id, tool=tool, state=state)
                elif isinstance(turn, (ReadToolCall, WriteToolCall, EditToolCall, GrepToolCall, GlobToolCall, BashToolCall, WebFetchToolCall, SubagentToolCall, SkillToolCall)):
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
                    if (not isinstance(state, dict) or state.get("attachments", []) != []
                            or not OpenCodeContext.jsonEqual(state.get("input"), turn.request)
                            or set(response) - {"state", "metadata", "extra"}):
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
                if part["type"] == "tool":
                    timing = part["state"].get("time", {})
                    if not isinstance(timing, dict):
                        raise NotImplementedError("OpenCode cannot replay this tool time")
                    if "compacted" in timing:
                        raise NotImplementedError("OpenCode pruned tool results cannot be replayed")
            for item in document["messages"][start:]:
                message_turn_ids[item["info"]["id"]] = [turn.id]
        return OpenCodeContext(document, message, guidance, workspace,
                               prompt_id=None if current is None else current.id,
                               message_turn_ids=message_turn_ids)

    def deserialize(self, actx, hctx):
        """Apply the supplied span, preserving its verified prefix on error."""
        source = hctx
        if not isinstance(source, OpenCodeContext):
            raise TypeError("Expected OpenCodeContext")
        if not isinstance(actx, AgentContext):
            raise TypeError("Expected AgentContext")
        def partToTurn(part):
            kind = part.get("type")
            if kind in ("text", "reasoning"):
                timing = part.get("time", {})
                if not isinstance(timing, dict):
                    raise ValueError("Invalid OpenCode part time")
                if not isinstance(part.get("text"), str):
                    raise ValueError("Invalid OpenCode text part")
                if "end" not in timing:
                    raise EOFError("OpenCode text part is unfinished")
                if type(timing["end"]) is not int:
                    raise ValueError("Invalid OpenCode part end time")
                if part.get("synthetic") or part.get("ignored"):
                    raise NotImplementedError("Unsupported OpenCode assistant text")
                return (Answer(part["text"]) if kind == "text"
                        else Reasoning(ReasoningState.FULL, part["text"]))
            if not isinstance(kind, str):
                raise ValueError("Invalid OpenCode part")
            if kind == "tool":
                if (not isinstance(part.get("tool"), str) or not part["tool"]
                        or not isinstance(part.get("callID"), str) or not part["callID"]):
                    raise ValueError("Invalid OpenCode tool identity")
                state = part.get("state")
                if not isinstance(state, dict) or not isinstance(state.get("time", {}), dict):
                    raise ValueError("Invalid OpenCode export tool state")
                if "compacted" in state.get("time", {}):
                    raise NotImplementedError("OpenCode pruned tool results cannot be replayed")
                wire_status = state.get("status")
                if wire_status in ("pending", "running"):
                    raise EOFError("OpenCode tool part is unfinished")
                if not isinstance(state.get("input"), dict):
                    raise ValueError("Invalid OpenCode tool part")
                status = {"completed": Status.SUCCEEDED, "error": Status.FAILED}.get(wire_status) if isinstance(wire_status, str) else None
                if status is None:
                    raise ValueError("Invalid OpenCode tool state")
                if status is Status.SUCCEEDED and not isinstance(state.get("output"), str):
                    raise ValueError("Invalid OpenCode tool output")
                error = state.get("error") if status is Status.FAILED else None
                if status is Status.FAILED and (not isinstance(error, str) or not error):
                    raise ValueError("Invalid OpenCode tool error")
                if state.get("attachments", []) != []:
                    attachments = state["attachments"]
                    if not isinstance(attachments, list):
                        raise ValueError("Invalid OpenCode tool attachments")
                    request, metadata = state["input"], state.get("metadata")
                    if (part["tool"] != "read" or status is not Status.SUCCEEDED or len(attachments) != 1
                            or set(part) - {"id", "sessionID", "messageID", "type", "tool", "callID", "state"}
                            or set(state) - {"status", "input", "output", "title", "metadata", "time", "attachments"}
                            or set(request) - {"filePath", "offset", "limit"}
                            or not isinstance(request.get("filePath"), str) or not request["filePath"]
                            or not isinstance(metadata, dict) or metadata.get("truncated") is not False
                            or metadata.get("loaded", []) or set(metadata) - {"truncated", "preview", "loaded"}
                            or metadata.get("preview", state["output"]) != state["output"]):
                        raise NotImplementedError("Cannot associate OpenCode tool attachments with a read source")
                    attachment = attachments[0]
                    if (not isinstance(attachment, dict) or attachment.get("type") != "file"
                            or not isinstance(attachment.get("mime"), str) or not isinstance(attachment.get("url"), str)
                            or any(attachment.get(key, part[key]) != part[key] for key in ("messageID", "sessionID"))):
                        raise ValueError("Invalid OpenCode read attachment")
                    url, mime = attachment["url"], attachment["mime"]
                    if (set(attachment) - {"id", "messageID", "sessionID", "type", "mime", "url"}
                            or mime not in ("image/png", "image/jpeg", "image/webp", "application/pdf")
                            or not url.startswith(f"data:{mime};base64,")):
                        raise NotImplementedError("Unsupported OpenCode read attachment")
                    base64.b64decode(url.split(",", 1)[1], validate=True)
                    path = Path(request["filePath"])
                    resolved = (source.workspace / path).resolve()
                    if not resolved.is_relative_to(source.workspace.resolve()):
                        raise NotImplementedError("OpenCode read attachment is outside the workspace")
                    file = File(resolved)
                    encoded, mime = file.read()
                    if f"data:{mime};base64,{encoded}" != url:
                        raise NotImplementedError("OpenCode read attachment disagrees with the source file")
                    turn = ReadToolCall(part["callID"], status, path, [state["output"], file], False,
                                        request.get("offset"), request.get("limit"), error)
                else:
                    if part["tool"] == "read" and state.get("output") in (
                        "Image read successfully", "PDF read successfully",
                    ):
                        raise NotImplementedError("OpenCode read omitted its attachment")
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
                return turn
            if kind in ("step-start", "step-finish", "snapshot", "patch"):
                return None
            raise NotImplementedError("Unsupported OpenCode part")

        start = len(actx.turns)
        turn_positions = {turn.id: index for index, turn in enumerate(actx.turns)}

        def appendTurn(turn):
            if turn.id in turn_positions:
                raise ValueError("Duplicate OpenCode turn ID")
            if isinstance(turn, Compaction) and turn.replaces_through not in turn_positions:
                raise ValueError("OpenCode compaction must replace an earlier turn")
            turn_positions[turn.id] = len(actx.turns)
            actx.turns.append(turn)

        if not source.export_ready:
            if source.message is not None or not source.observed_parts:
                return None, None
            for (msg_id, _), part in source.observed_parts.items():
                if not isinstance(part, dict):
                    continue
                try:
                    turn = partToTurn(part)
                except (EOFError, NotImplementedError, ValueError, TypeError):
                    continue
                if turn is not None:
                    appendTurn(turn)
                    source.message_turn_ids.setdefault(msg_id, []).append(turn.id)
            return None, actx.turns[start:] or None

        def messageId(message):
            info = message.get("info") if isinstance(message, dict) else None
            identifier = info.get("id") if isinstance(info, dict) else None
            return identifier if isinstance(identifier, str) and identifier else None

        def checked(index):
            checkBoundary((index, 0))
            message = messages[index]
            identifier = messageId(message)
            if (identifier is None or positions[identifier] != index
                    or not isinstance(message.get("parts"), list)
                    or message["info"].get("role") not in ("user", "assistant")
                    or message["info"].get("sessionID") != source.session_id):
                raise ValueError("Invalid OpenCode export message")
            return message

        def checkPart(message, part):
            identifier = message["info"]["id"]
            offset = positions[identifier]
            position = (offset, part_offsets.get(offset, 0))
            checkBoundary(position)
            part_offsets[offset] = position[1] + 1
            if (not isinstance(part, dict) or not isinstance(part.get("id"), str) or not part["id"]
                    or part["id"] in part_ids or part.get("messageID") != identifier
                    or part.get("sessionID") != source.session_id):
                raise ValueError("Invalid OpenCode export part linkage")
            part_ids.add(part["id"])
            if part["id"] in observed_part_ids and not source.jsonEqual(
                source.observed_parts.get((identifier, part["id"])), part,
            ):
                raise ValueError("OpenCode export disagrees with an observed part")
            if part.get("type") == "tool":
                if (not isinstance(part.get("tool"), str) or not part["tool"]
                        or not isinstance(part.get("callID"), str) or not part["callID"]):
                    raise ValueError("Invalid OpenCode tool identity")
                state = part.get("state")
                if not isinstance(state, dict) or not isinstance(state.get("time", {}), dict):
                    raise ValueError("Invalid OpenCode export tool state")
                if "compacted" in state.get("time", {}):
                    raise NotImplementedError("OpenCode pruned tool results cannot be replayed")

        def ordinary(message):
            for part in message["parts"]:
                checkPart(message, part)
                yield part, partToTurn(part)

        def continuation(message):
            if message["info"]["role"] != "user":
                return None
            parts = message["parts"]
            marked = [part for part in parts if isinstance(part, dict) and isinstance(part.get("metadata"), dict)
                      and part["metadata"].get("compaction_continue") is True]
            if not marked:
                return None
            if len(parts) != 1 or marked[0].get("type") != "text" or marked[0].get("synthetic") is not True or marked[0].get("ignored"):
                raise NotImplementedError("Unsupported OpenCode compaction continuation parts")
            text = marked[0].get("text")
            if not isinstance(text, str) or not text.strip():
                raise ValueError("Invalid OpenCode compaction continuation text")
            return text

        prefix = source.document.get("prefix", [])
        if [item["info"]["id"] for item in prefix] != list(source.message_turn_ids):
            raise ValueError("Invalid OpenCode prefix evidence")
        last_position = -1
        for ids in source.message_turn_ids.values():
            for turn_id in ids:
                position = turn_positions.get(turn_id, -1)
                if position < 0 or position < last_position:
                    raise ValueError("OpenCode imported turn is missing or out of order in the target")
                last_position = position
        emitted_parts = source.document.get("emitted_parts")
        if not isinstance(emitted_parts, dict):
            emitted_parts = {}
        if source.prompt_id is not None:
            prompt_pos = turn_positions.get(source.prompt_id, -1)
            emitted_id_set = set(emitted_parts.values())
            if (prompt_pos < 0 or not isinstance(actx.turns[prompt_pos], Prompt)
                    or last_position >= prompt_pos
                    or any(turn.id not in emitted_id_set for turn in actx.turns[prompt_pos + 1:])):
                raise ValueError("OpenCode requires the original current prompt in the target")
        messages = [*prefix, *source.document["messages"]]
        positions = {}
        for offset, item in enumerate(messages):
            identifier = messageId(item)
            if identifier is not None:
                positions.setdefault(identifier, offset)
        imported_count = len(source.message_turn_ids)
        observed_part_ids = {part_id for _, part_id in source.observed_parts}
        part_offsets = {}
        exported_positions = {}
        for offset, item in enumerate(messages[imported_count:], imported_count):
            if isinstance(item, dict) and isinstance(item.get("parts"), list):
                for part_index, part in enumerate(item["parts"]):
                    if isinstance(part, dict) and isinstance(part.get("id"), str):
                        exported_positions.setdefault((messageId(item), part["id"]), part_index)
        missing_boundary = (len(messages) + 1, 0)
        # Without an export coordinate, stop after the last corroborated observation.
        after_message = imported_count
        part_cursors = {}
        for owner, part_id in source.observed_parts:
            offset = positions.get(owner)
            part_cursor = part_cursors.get(owner, 0)
            found = exported_positions.get((owner, part_id))
            if found is None:
                boundary = (after_message, 0) if offset is None else (offset, part_cursor)
                missing_boundary = min(missing_boundary, boundary)
            else:
                part_cursors[owner] = max(part_cursor, found + 1)
                after_message = offset + 1

        def checkBoundary(position):
            if position >= missing_boundary:
                raise ValueError("OpenCode export omitted an observed part")
        mapped = dict(source.message_turn_ids)
        index = imported_count
        part_ids = {part["id"] for message in messages[:index] for part in message["parts"]}
        previous_compaction_end = 0
        expected_parent = None
        for offset, message in enumerate(messages[:index]):
            info = message["info"]
            if info["role"] == "user" and not any(part.get("type") == "compaction" for part in message["parts"]):
                expected_parent = info["id"]
            if info.get("summary") is True or continuation(message) is not None:
                previous_compaction_end = offset + 1
        if source.prompt_id is not None:
            if index == len(messages):
                raise EOFError("OpenCode export omitted the current prompt")
            prompt = checked(index)
            for part in prompt["parts"]:
                checkPart(prompt, part)
            checkBoundary((index, len(prompt["parts"])))
            if prompt["info"]["role"] != "user" or continuation(prompt) is not None:
                raise ValueError("First new OpenCode message does not match the current prompt")
            parts, expected = prompt["parts"], source.message
            files = expected[:-1] if isinstance(expected, list) else []
            if len(parts) != 3 * len(files) + 1:
                if files:
                    raise NotImplementedError("OpenCode did not export all current attachments")
                raise ValueError("First new OpenCode message does not match the current prompt")
            for index_file, file in enumerate(files):
                call, receipt, attachment = parts[3 * index_file:3 * index_file + 3]
                prefix = "Called the Read tool with the following input: "
                if (any(part.get("synthetic") is not True or part.get("ignored") for part in (call, receipt, attachment))
                        or call.get("type") != "text" or not isinstance(call.get("text"), str)
                        or not call["text"].startswith(prefix) or receipt.get("type") != "text"):
                    raise NotImplementedError("OpenCode did not confirm the source of a current attachment")
                expected_receipt = "PDF read successfully" if file["mime"] == "application/pdf" else "Image read successfully"
                if (receipt.get("text") != expected_receipt
                        or Json.loads(call["text"][len(prefix):]) != {"filePath": file["path"]}
                        or any(attachment.get(key) != file[key] for key in ("type", "filename", "mime", "url"))):
                    raise NotImplementedError("OpenCode replaced or reordered a current attachment")
            expected_text = expected[-1]["text"] if files else expected
            text = parts[-1]
            if (text.get("type") != "text" or text.get("synthetic") or text.get("ignored")
                    or text.get("text") != expected_text):
                raise ValueError("First new OpenCode message does not match the current prompt")
            mapped[prompt["info"]["id"]] = [source.prompt_id]
            expected_parent = prompt["info"]["id"]
            index += 1

        def parse(index, expected_parent, previous_compaction_end):
            message = checked(index)
            info, parts = message["info"], message["parts"]
            identifier = info["id"]
            if info["role"] == "user":
                for part in parts:
                    checkPart(message, part)
                checkBoundary((index, len(parts)))
                if not any(part.get("type") == "compaction" for part in parts):
                    if continuation(message) is not None:
                        raise ValueError("OpenCode continuation has no adjacent summary")
                    if (source.prompt_id is not None or len(parts) != 1
                            or parts[0].get("type") != "text" or parts[0].get("synthetic")
                            or parts[0].get("ignored") or parts[0].get("metadata")
                            or info.get("system") is not None or info.get("tools")):
                        raise NotImplementedError("Unsupported OpenCode user message")
                    text = parts[0].get("text")
                    if not isinstance(text, str):
                        raise ValueError("Invalid OpenCode user text")
                    turn = Prompt(text)
                    appendTurn(turn)
                    mapped[identifier] = [turn.id]
                    return index + 1, identifier, previous_compaction_end
                if len(parts) != 1:
                    raise NotImplementedError("Unsupported OpenCode compaction marker parts")
                marker = parts[0]
                if index + 1 == len(messages):
                    raise ValueError("OpenCode compaction marker has no summary")
                summary = checked(index + 1)
                summary_info = summary["info"]
                if (summary_info["role"] != "assistant" or summary_info.get("summary") is not True
                        or summary_info.get("parentID") != identifier or summary_info.get("finish") != "stop"
                        or summary_info.get("error") is not None):
                    raise ValueError("OpenCode compaction summary is incomplete or mislinked")
                completed = summary_info.get("time")
                if not isinstance(completed, dict) or type(completed.get("completed")) is not int:
                    raise ValueError("OpenCode compaction summary has not completed")
                for part in summary["parts"]:
                    checkPart(summary, part)
                checkBoundary((index + 1, len(summary["parts"])))
                visible = [part for part in summary["parts"]
                           if part.get("type") not in ("step-start", "step-finish", "snapshot", "patch")]
                if (len(visible) != 1 or visible[0].get("type") != "text"
                        or visible[0].get("metadata") or visible[0].get("synthetic") or visible[0].get("ignored")):
                    raise NotImplementedError("OpenCode compaction summary must be a single text part")
                text = visible[0].get("text")
                timing = visible[0].get("time")
                if (not isinstance(text, str) or not text.strip() or not isinstance(timing, dict)
                        or type(timing.get("end")) is not int):
                    raise ValueError("Invalid OpenCode compaction summary text")
                tail = index
                if "tail_start_id" in marker:
                    tail_id = marker["tail_start_id"]
                    if not isinstance(tail_id, str) or tail_id not in positions or positions[tail_id] >= index:
                        raise ValueError("Invalid OpenCode compaction tail reference")
                    tail = positions[tail_id]
                if marker.get("overflow") is True:
                    raise NotImplementedError("OpenCode overflow compaction replay is unsupported")
                if "tail_start_id" in marker:
                    if tail < previous_compaction_end or not mapped.get(tail_id):
                        raise NotImplementedError("OpenCode compaction tail cannot be replayed losslessly")
                for retained in messages[tail:index]:
                    retained_info = retained["info"]
                    if retained_info["role"] != "assistant":
                        continue
                    retained_parts = [part for part in retained["parts"]
                                      if part.get("type") in ("text", "reasoning", "tool")]
                    if (retained_info.get("error") is not None or len(retained_parts) > 1
                            or any(part.get("metadata") for part in retained_parts
                                   if part["type"] in ("text", "reasoning"))
                            or len(retained_parts) != len(mapped.get(retained_info["id"], ()))):
                        raise NotImplementedError("OpenCode retained assistant message cannot be replayed losslessly")
                boundary = next((ids[-1] for item in reversed(messages[:tail])
                                 if (ids := mapped.get(item["info"]["id"]))), None)
                if boundary is None:
                    raise NotImplementedError("OpenCode compaction has no mappable prefix boundary")
                end = index + 2
                followup = None
                if (end < len(messages) and messageId(messages[end]) is not None
                        and messages[end]["info"].get("role") == "user"
                        and isinstance(messages[end].get("parts"), list)):
                    followup = continuation(messages[end])
                if followup is not None:
                    if marker.get("auto") is not True:
                        raise ValueError("OpenCode manual compaction has an automatic continuation")
                    following = checked(end)
                    for part in following["parts"]:
                        checkPart(following, part)
                    checkBoundary((end, len(following["parts"])))
                    expected_parent = following["info"]["id"]
                    end += 1
                turn = Compaction(text, boundary, followup)
                appendTurn(turn)
                for item in messages[index:end]:
                    mapped[item["info"]["id"]] = [turn.id]
                return end, expected_parent, end
            if info.get("summary") is True:
                raise ValueError("OpenCode summary has no adjacent compaction marker")
            if expected_parent is None or info.get("parentID") != expected_parent:
                raise ValueError("OpenCode assistant has an invalid user parent")
            for part, turn in ordinary(message):
                if turn is None:
                    continue
                emitted_id = emitted_parts.get((identifier, part["id"]))
                if emitted_id is not None:
                    if emitted_id not in turn_positions:
                        raise ValueError("OpenCode live-emitted turn is missing from the target")
                    mapped.setdefault(identifier, []).append(emitted_id)
                    continue
                appendTurn(turn)
                mapped.setdefault(identifier, []).append(turn.id)
            checkBoundary((index, len(parts)))
            return index + 1, expected_parent, previous_compaction_end

        persist = None
        if "persist" in source.document:
            persist = PersistContext.fromJson(source.document["persist"])
            actx.persist.merge(persist)
        while index < len(messages):
            index, expected_parent, previous_compaction_end = parse(index, expected_parent, previous_compaction_end)
        checkBoundary((index, 0))
        return persist, actx.turns[start:] or None
