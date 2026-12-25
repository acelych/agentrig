"""Caller-owned persistent and ordered conversational context."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from copy import deepcopy
from enum import Enum
import os
from pathlib import Path
from threading import Lock
from time import time_ns
from uuid import uuid4

from .misc import File, Json, JsonValue, Status


class PersistContext:
    def __init__(self, system: str | None = None,
                 instructions: list[str | Path] | None = None,
                 tools: list[ToolDesc] | None = None,
                 skills: Mapping[str, tuple[str, str | Path]] | None = None):
        if instructions is not None and not isinstance(instructions, list):
            raise ValueError("instructions must be a list")
        if tools is not None and not isinstance(tools, list):
            raise ValueError("tools must be a list")
        if skills is not None and not isinstance(skills, Mapping):
            raise ValueError("skills must be a mapping")
        self.system = system
        self.instructions = [] if instructions is None else list(instructions)
        self.tools: list[ToolDesc] = [] if tools is None else deepcopy(tools)
        self.skills = {} if skills is None else dict(skills)
        self.validate()

    def validate(self):
        if self.system is not None and not isinstance(self.system, str):
            raise ValueError("system must be a string or None")
        if not isinstance(self.instructions, list) or any(
                not isinstance(entry, (str, Path)) for entry in self.instructions):
            raise ValueError("instructions must contain strings or paths")
        if not isinstance(self.tools, list) or any(not isinstance(tool, ToolDesc) for tool in self.tools):
            raise ValueError("tools must be a list of ToolDesc")
        for tool in self.tools:
            tool.validate()
        if not isinstance(self.skills, dict):
            raise ValueError("skills must be a dictionary")
        for name, pair in self.skills.items():
            if (not isinstance(name, str) or not name or
                    not isinstance(pair, tuple) or len(pair) != 2 or
                    not isinstance(pair[0], str) or not isinstance(pair[1], (str, Path))):
                raise ValueError("invalid skill")

    def merge(self, source: PersistContext) -> None:
        """Apply a supplied fragment to this context in place."""
        if not isinstance(source, PersistContext):
            raise TypeError("source must be a PersistContext")
        self.validate()
        source.validate()
        if source.system is not None:
            self.system = source.system
        self.instructions.extend(source.instructions)
        self.tools.extend(deepcopy(source.tools))
        self.skills.update(source.skills)

    def toJson(self):
        self.validate()

        def encodeMaterial(value):
            return {"path": str(value)} if isinstance(value, Path) else value

        return {
            "system": self.system,
            "instructions": [encodeMaterial(entry) for entry in self.instructions],
            "tools": [tool.toJson() for tool in self.tools],
            "skills": {name: [cue, encodeMaterial(body)] for name, (cue, body) in self.skills.items()},
        }

    @classmethod
    def fromJson(cls, value):
        Json.expectKeys(value, ("system", "instructions", "tools", "skills"))
        if not isinstance(value["instructions"], list) or not isinstance(value["tools"], list):
            raise ValueError("instructions and tools must be arrays")
        if not isinstance(value["skills"], dict):
            raise ValueError("skills must be an object")

        def decodeMaterial(entry):
            if isinstance(entry, str):
                return entry
            Json.expectKeys(entry, ("path",))
            if not isinstance(entry["path"], str):
                raise ValueError("path must be a string in JSON")
            return Path(entry["path"])

        skills = {}
        for name, pair in value["skills"].items():
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("invalid skill document")
            skills[name] = (pair[0], decodeMaterial(pair[1]))
        return cls(value["system"], [decodeMaterial(entry) for entry in value["instructions"]],
                   [ToolDesc.fromJson(tool) for tool in value["tools"]], skills)


class ToolDesc:
    def __init__(self, name: str | None = None, description: str | None = None,
                 parameters: Mapping[str, JsonValue] | None = None,
                 strict: bool | None = None, defer_loading: bool | None = None):
        self.name = name
        self.description = description
        self.parameters = Json.copy(parameters)
        self.strict = strict
        self.defer_loading = defer_loading
        self.validate()

    def validate(self):
        if any(value is not None and not isinstance(value, str) for value in (self.name, self.description)):
            raise ValueError("name and description must be strings or None")
        if self.parameters is not None:
            if not isinstance(self.parameters, Mapping):
                raise ValueError("parameters must be an object or None")
            Json.validate(self.parameters)
        if any(value is not None and type(value) is not bool for value in (self.strict, self.defer_loading)):
            raise ValueError("strict and defer_loading must be booleans or None")

    def toJson(self):
        self.validate()
        return {"name": self.name, "description": self.description, "parameters": Json.copy(self.parameters),
                "strict": self.strict, "defer_loading": self.defer_loading}

    @classmethod
    def fromJson(cls, value):
        if isinstance(value, Mapping) and ("harness" in value or "custom" in value):
            return CustomToolDesc.fromJson(value)
        Json.expectKeys(value, ("name", "description", "parameters", "strict", "defer_loading"))
        return cls(**value)


class CustomToolDesc(ToolDesc):
    def __init__(self, harness: str, custom: dict[str, JsonValue], *, name: str | None = None,
                 description: str | None = None, parameters: Mapping[str, JsonValue] | None = None,
                 strict: bool | None = None, defer_loading: bool | None = None):
        if not isinstance(custom, dict):
            raise ValueError("custom must be a dictionary")
        self.harness = harness
        self.custom = Json.copy(custom)
        super().__init__(name, description, parameters, strict, defer_loading)

    def validate(self):
        super().validate()
        if not isinstance(self.harness, str) or not self.harness:
            raise ValueError("harness must be a nonempty string")
        if not isinstance(self.custom, dict):
            raise ValueError("custom must be a dictionary")
        Json.validate(self.custom)

    def toJson(self):
        return super().toJson() | {"harness": self.harness, "custom": Json.copy(self.custom)}

    @classmethod
    def fromJson(cls, value):
        Json.expectKeys(value, ("name", "description", "parameters", "strict", "defer_loading", "harness", "custom"))
        return cls(**value)


class ReasoningState(str, Enum):
    FULL = "full"
    SUMMARY = "summary"
    UNAVAILABLE = "unavailable"


class TurnContext(ABC):
    def __init__(self, id=None):
        self.id = uuid4().hex if id is None else id

    @abstractmethod
    def validate(self):
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("turn id must be a nonempty string")

    @abstractmethod
    def toJson(self):
        raise NotImplementedError

    @classmethod
    def _parseFields(cls, arguments: dict, raw: Mapping) -> tuple[dict, Mapping]:
        return arguments, raw

    @classmethod
    def fromJson(cls, value):
        if not isinstance(value, Mapping) or not isinstance(value.get("type"), str):
            raise ValueError("turn document requires type")
        if not isinstance(value.get("id"), str) or not value["id"]:
            raise ValueError("turn document requires id")
        types = {"prompt": Prompt, "reasoning": Reasoning, "answer": Answer, "compaction": Compaction,
                 "read": ReadToolCall, "write": WriteToolCall, "edit": EditToolCall, "grep": GrepToolCall,
                 "glob": GlobToolCall, "bash": BashToolCall, "webfetch": WebFetchToolCall,
                 "subagent": SubagentToolCall, "skill": SkillToolCall, "custom": CustomToolCall}
        kind = value["type"]
        if kind not in types:
            raise ValueError("unknown turn type")
        target = types[kind]
        if not issubclass(target, cls):
            raise ValueError("turn document type does not match target class")
        arguments = dict(value)
        del arguments["type"]
        arguments, expected = target._parseFields(arguments, value)
        try:
            turn = target(**arguments)
        except TypeError as error:
            raise ValueError("invalid turn document") from error
        if turn.toJson() != expected:
            raise ValueError("turn document is not canonical")
        return turn


class Prompt(TurnContext):
    def __init__(self, content: str | list[str | Path | File | set[str]], *, id=None):
        super().__init__(id)
        self.content: str | list[str | File | set[str]]
        if isinstance(content, list):
            self.content = []
            for entry in content:
                if isinstance(entry, Path):
                    entry = File(entry)
                elif isinstance(entry, set):
                    entry = set(entry)
                self.content.append(entry)
        else:
            self.content = content
        self.validate()

    @classmethod
    def _parseFields(cls, arguments: dict, raw: Mapping) -> tuple[dict, Mapping]:
        Json.expectKeys(raw, ("type", "id", "content"))
        if isinstance(arguments.get("content"), list):
            content = []
            parts = []
            for entry in arguments["content"]:
                if not isinstance(entry, Mapping):
                    raise ValueError("mixed content requires tagged objects")
                tag = entry.get("type")
                if tag == "text":
                    Json.expectKeys(entry, ("type", "text"))
                    if not isinstance(entry["text"], str):
                        raise ValueError("text content must be a string")
                    content.append(entry["text"])
                elif tag == "file":
                    Json.expectKeys(entry, ("type", "path"))
                    if not isinstance(entry["path"], str) or not Path(entry["path"]).is_absolute():
                        raise ValueError("file reference requires an absolute path")
                    attachment = File(Path(entry["path"]))
                    content.append(attachment)
                    entry = {"type": "file", "path": str(attachment.path)}
                elif tag == "skills":
                    Json.expectKeys(entry, ("type", "names"))
                    names = entry["names"]
                    if not isinstance(names, list) or any(not isinstance(name, str) for name in names):
                        raise ValueError("skill names must be an array of strings")
                    content.append(set(names))
                else:
                    raise ValueError("unknown mixed content tag")
                parts.append(entry)
            arguments["content"] = content
            return arguments, dict(raw, content=parts)
        return arguments, raw

    def validate(self):
        super().validate()
        if isinstance(self.content, str):
            return
        if not isinstance(self.content, list) or not self.content:
            raise ValueError("prompt content must be a string or a nonempty list")
        for entry in self.content:
            if isinstance(entry, (str, File)):
                continue
            if not isinstance(entry, set) or not entry or any(
                    not isinstance(name, str) or not name.strip() for name in entry):
                raise ValueError("prompt items must be text, files or nonempty sets of skill names")

    @staticmethod
    def fromInput(value: Prompt | str | list[str | Path | set[str]]) -> Prompt:
        if isinstance(value, Prompt):
            value.validate()
            return value
        if isinstance(value, str) or (isinstance(value, list) and all(
                isinstance(entry, (str, Path, set)) for entry in value)):
            return Prompt(value)
        raise ValueError("prompt must be a Prompt, string or list of strings, paths and skill sets")

    def toJson(self):
        self.validate()
        document = {"type": "prompt", "id": self.id}
        if isinstance(self.content, str):
            return document | {"content": self.content}
        parts = []
        for entry in self.content:
            if isinstance(entry, str):
                parts.append({"type": "text", "text": entry})
            elif isinstance(entry, File):
                parts.append({"type": "file", "path": str(entry.path)})
            else:
                parts.append({"type": "skills", "names": sorted(entry)})
        return document | {"content": parts}

class Reasoning(TurnContext):
    def __init__(self, state, content=None, *, id=None):
        super().__init__(id)
        self.state = ReasoningState(state)
        self.content = content
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.state, ReasoningState) or (self.content is not None and not isinstance(self.content, str)):
            raise ValueError("invalid reasoning")

    def toJson(self):
        self.validate()
        return {"type": "reasoning", "id": self.id, "state": self.state.value, "content": self.content}

class Answer(TurnContext):
    def __init__(self, content, *, id=None):
        super().__init__(id)
        self.content = content
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.content, str):
            raise ValueError("answer content must be a string")

    def toJson(self):
        self.validate()
        return {"type": "answer", "id": self.id, "content": self.content}

class Compaction(TurnContext):
    def __init__(self, content, replaces_through, continuation=None, *, id=None):
        super().__init__(id)
        self.content = content
        self.replaces_through = replaces_through
        self.continuation = continuation
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.content, str) or not self.content:
            raise ValueError("compaction content must be a nonempty string")
        if not isinstance(self.replaces_through, str) or not self.replaces_through:
            raise ValueError("replaces_through must be a nonempty turn id")
        if self.continuation is not None and (not isinstance(self.continuation, str) or not self.continuation):
            raise ValueError("continuation must be a nonempty string or None")

    def toJson(self):
        self.validate()
        return {"type": "compaction", "id": self.id, "content": self.content,
                "replaces_through": self.replaces_through, "continuation": self.continuation}

class ToolCall(TurnContext, ABC):
    def __init__(self, call_id, status, error, *, id=None):
        super().__init__(id)
        self.call_id = call_id
        self.status: Status = status
        self.error = error

    @classmethod
    def _parseFields(cls, arguments: dict, raw: Mapping) -> tuple[dict, Mapping]:
        statuses = {status.name.lower(): status for status in Status.members()}
        status = arguments.get("status")
        if not isinstance(status, str) or status not in statuses:
            raise ValueError("invalid tool status document")
        arguments["status"] = statuses[status]
        return arguments, raw

    @abstractmethod
    def validate(self):
        super().validate()
        if not isinstance(self.call_id, str) or not self.call_id:
            raise ValueError("invalid tool identity")
        if not isinstance(self.status, Status):
            raise TypeError("tool status must be a Status member")
        if self.status not in (Status.SUCCEEDED, Status.FAILED, Status.CANCELLED,
                               Status.TIMEOUT, Status.UNSUPPORTED, Status.REJECTED):
            raise ValueError("tool status must be terminal")
        if self.error is not None and (not isinstance(self.error, str) or not self.error):
            raise ValueError("invalid tool error")
        if self.status == Status.SUCCEEDED and self.error is not None:
            raise ValueError("successful tool cannot have an error")

    @abstractmethod
    def toJson(self):
        self.validate()
        return {"id": self.id, "call_id": self.call_id, "status": self.status.name.lower(), "error": self.error}

class ReadToolCall(ToolCall):
    def __init__(self, call_id, status, path, content: str | list[str | File], truncated,
                 offset=None, limit=None, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.path, self.offset, self.limit = Path(path), offset, limit
        self.content = list(content) if isinstance(content, list) else content
        self.truncated = truncated
        self.validate()

    @classmethod
    def _parseFields(cls, arguments: dict, raw: Mapping) -> tuple[dict, Mapping]:
        arguments, expected = super()._parseFields(arguments, raw)
        if isinstance(arguments.get("content"), list):
            content = []
            parts = []
            for entry in arguments["content"]:
                if not isinstance(entry, Mapping):
                    raise ValueError("mixed content requires tagged objects")
                tag = entry.get("type")
                if tag == "text":
                    Json.expectKeys(entry, ("type", "text"))
                    if not isinstance(entry["text"], str):
                        raise ValueError("text content must be a string")
                    content.append(entry["text"])
                elif tag == "file":
                    Json.expectKeys(entry, ("type", "path"))
                    if not isinstance(entry["path"], str) or not Path(entry["path"]).is_absolute():
                        raise ValueError("file reference requires an absolute path")
                    attachment = File(Path(entry["path"]))
                    content.append(attachment)
                    entry = {"type": "file", "path": str(attachment.path)}
                else:
                    raise ValueError("unknown mixed content tag")
                parts.append(entry)
            arguments["content"] = content
            return arguments, dict(expected, content=parts)
        return arguments, expected

    def validate(self):
        super().validate()
        if not isinstance(self.path, Path) or type(self.truncated) is not bool:
            raise ValueError("invalid read result")
        if not isinstance(self.content, str) and (not isinstance(self.content, list) or any(
                not isinstance(entry, (str, File)) for entry in self.content)):
            raise ValueError("read content must be text or a list of text and files")
        if any(v is not None and (type(v) is not int or v < 0) for v in (self.offset, self.limit)):
            raise ValueError("invalid read range")

    def toJson(self):
        document = super().toJson()
        content = self.content
        if isinstance(content, list):
            content = [{"type": "text", "text": entry} if isinstance(entry, str)
                       else {"type": "file", "path": str(entry.path)} for entry in content]
        return document | {"type": "read", "path": str(self.path), "offset": self.offset, "limit": self.limit,
                           "content": content, "truncated": self.truncated}

class WriteToolCall(ToolCall):
    def __init__(self, call_id, status, path, content, existed=None, output="", error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.path, self.content, self.existed, self.output = Path(path), content, existed, output
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.path, Path) or not isinstance(self.content, str) or (self.existed is not None and type(self.existed) is not bool) or not isinstance(self.output, str):
            raise ValueError("invalid write result")

    def toJson(self):
        return super().toJson() | {"type": "write", "path": str(self.path), "content": self.content,
                                  "existed": self.existed, "output": self.output}

class EditToolCall(ToolCall):
    def __init__(self, call_id, status, path, line, before, after, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.path, self.line, self.before, self.after = Path(path), line, before, after
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.path, Path) or type(self.line) is not int or self.line < 1 or not isinstance(self.before, str) or not isinstance(self.after, str):
            raise ValueError("invalid edit")

    def toJson(self):
        return super().toJson() | {"type": "edit", "path": str(self.path), "line": self.line,
                                  "before": self.before, "after": self.after}

class GrepToolCall(ToolCall):
    def __init__(self, call_id, status, pattern, matches, truncated, path=None, include=None, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.pattern, self.path, self.include = pattern, None if path is None else Path(path), include
        if not isinstance(matches, (tuple, list)):
            raise ValueError("matches must be a sequence")
        self.matches, self.truncated = tuple(Json.copy(match) for match in matches), truncated
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.pattern, str) or (self.path is not None and not isinstance(self.path, Path)) or (self.include is not None and not isinstance(self.include, str)) or type(self.truncated) is not bool or not isinstance(self.matches, tuple) or any(not isinstance(m, Mapping) for m in self.matches):
            raise ValueError("invalid grep result")
        for match in self.matches:
            Json.validate(match)

    def toJson(self):
        return super().toJson() | {"type": "grep", "pattern": self.pattern,
                                  "path": None if self.path is None else str(self.path),
                                  "include": self.include, "matches": [Json.copy(match) for match in self.matches],
                                  "truncated": self.truncated}

class GlobToolCall(ToolCall):
    def __init__(self, call_id, status, pattern, path=None, matches=(), truncated=False, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        if not isinstance(matches, (tuple, list)):
            raise ValueError("matches must be a sequence")
        self.pattern, self.path = pattern, None if path is None else Path(path)
        self.matches, self.truncated = tuple(Path(p) for p in matches), truncated
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.pattern, str) or (self.path is not None and not isinstance(self.path, Path)) or not isinstance(self.matches, tuple) or any(not isinstance(p, Path) for p in self.matches) or type(self.truncated) is not bool:
            raise ValueError("invalid glob result")

    def toJson(self):
        return super().toJson() | {"type": "glob", "pattern": self.pattern,
                                  "path": None if self.path is None else str(self.path),
                                  "matches": [str(path) for path in self.matches],
                                  "truncated": self.truncated}

class WebFetchToolCall(ToolCall):
    def __init__(self, call_id, status, url, format=None, content="", content_type=None, truncated=False, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.url, self.format, self.content, self.content_type, self.truncated = url, format, content, content_type, truncated
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.url, str) or not isinstance(self.content, str) or (self.format is not None and not isinstance(self.format, str)) or (self.content_type is not None and not isinstance(self.content_type, str)) or type(self.truncated) is not bool:
            raise ValueError("invalid web fetch result")

    def toJson(self):
        return super().toJson() | {"type": "webfetch", "url": self.url, "format": self.format, "content": self.content,
                                  "content_type": self.content_type, "truncated": self.truncated}

class SubagentToolCall(ToolCall):
    def __init__(self, call_id, status, agent_type, description, prompt, output="", session_id=None, error=None,
                 *, requested_session_id: str | None = None, id=None):
        super().__init__(call_id, status, error, id=id)
        self.agent_type, self.description, self.prompt = agent_type, description, prompt
        self.requested_session_id = requested_session_id
        self.output, self.session_id = output, session_id
        self.validate()

    def validate(self):
        super().validate()
        if (not all(isinstance(v, str) for v in (self.agent_type, self.description, self.prompt, self.output))
                or any(v is not None and not isinstance(v, str) for v in (self.requested_session_id, self.session_id))):
            raise ValueError("invalid subagent result")

    def toJson(self):
        return super().toJson() | {"type": "subagent", "agent_type": self.agent_type, "description": self.description,
                                  "prompt": self.prompt, "requested_session_id": self.requested_session_id,
                                  "output": self.output, "session_id": self.session_id}


class SkillToolCall(ToolCall):
    def __init__(self, call_id: str, status: Status, name: str, output: str,
                 directory: str | Path | None = None, error: str | None = None, *, id: str | None = None):
        super().__init__(call_id, status, error, id=id)
        self.name = name
        self.output = output
        self.directory = None if directory is None else Path(directory)
        self.validate()

    def validate(self):
        super().validate()
        if (not isinstance(self.name, str) or not self.name.strip() or not isinstance(self.output, str)
                or (self.directory is not None and not isinstance(self.directory, Path))):
            raise ValueError("invalid skill result")

    def toJson(self):
        return super().toJson() | {"type": "skill", "name": self.name, "output": self.output,
                                  "directory": None if self.directory is None else str(self.directory)}

class BashToolCall(ToolCall):
    def __init__(self, call_id, status, command, stdout, stderr, workdir=None, input=None, exit_code=None, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.command, self.workdir, self.input = command, None if workdir is None else Path(workdir), input
        self.exit_code, self.stdout, self.stderr = exit_code, stdout, stderr
        self.validate()

    def validate(self):
        super().validate()
        if not all(isinstance(v, str) for v in (self.command, self.stdout, self.stderr)) or (self.workdir is not None and not isinstance(self.workdir, Path)) or (self.input is not None and not isinstance(self.input, str)) or (self.exit_code is not None and type(self.exit_code) is not int):
            raise ValueError("invalid bash result")

    def toJson(self):
        return super().toJson() | {"type": "bash", "command": self.command,
                                  "workdir": None if self.workdir is None else str(self.workdir),
                                  "input": self.input, "exit_code": self.exit_code,
                                  "stdout": self.stdout, "stderr": self.stderr}

class CustomToolCall(ToolCall):
    def __init__(self, call_id, status, harness_name, name, request, response, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.harness_name, self.name = harness_name, name
        self.request, self.response = Json.copy(request), Json.copy(response)
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.harness_name, str) or not self.harness_name or not isinstance(self.name, str) or not self.name or not isinstance(self.request, Mapping) or not isinstance(self.response, Mapping):
            raise ValueError("invalid custom tool")
        Json.validate(self.request)
        Json.validate(self.response)

    def toJson(self):
        return super().toJson() | {"type": "custom", "harness_name": self.harness_name, "name": self.name,
                                  "request": Json.copy(self.request), "response": Json.copy(self.response)}

class AgentContext:
    def __init__(self, *, persist=None, turns=None):
        self.id = f"{time_ns() // 1_000_000}-{uuid4().hex[:6]}"
        self.revision = 0
        if persist is not None and not isinstance(persist, PersistContext):
            raise ValueError("invalid context contents")
        self.persist = PersistContext() if persist is None else deepcopy(persist)
        if turns is not None and not isinstance(turns, list):
            raise ValueError("invalid context contents")
        self.turns = [] if turns is None else list(turns)
        self.lock = Lock()
        self.validate()

    def fork(self) -> AgentContext:
        if not self.lock.acquire(blocking=False):
            raise RuntimeError("Cannot fork AgentContext while it is locked")
        try:
            self.validate()
            return AgentContext(
                persist=self.persist,
                # File references are already resolved. Only loading checks them again.
                turns=[deepcopy(turn) if isinstance(turn, (Prompt, ReadToolCall))
                       else TurnContext.fromJson(turn.toJson()) for turn in self.turns],
            )
        finally:
            self.lock.release()

    def __copy__(self):
        return self.fork()

    def __deepcopy__(self, memo):
        forked = self.fork()
        memo[id(self)] = forked
        return forked

    def validate(self):
        if not isinstance(self.id, str) or not self.id or type(self.revision) is not int or self.revision < 0:
            raise ValueError("invalid context identity or revision")
        if not isinstance(self.persist, PersistContext) or not isinstance(self.turns, list):
            raise ValueError("invalid context contents")
        self.persist.validate()
        seen = set()
        for turn in self.turns:
            if not isinstance(turn, TurnContext):
                raise ValueError("turns must contain TurnContext")
            turn.validate()
            if turn.id in seen:
                raise ValueError("duplicate turn id")
            if isinstance(turn, Compaction) and turn.replaces_through not in seen:
                raise ValueError("compaction must reference an earlier turn")
            seen.add(turn.id)

    def toJson(self):
        self.validate()
        return {"id": self.id, "revision": self.revision, "persist": self.persist.toJson(), "turns": [turn.toJson() for turn in self.turns]}

    @classmethod
    def fromJson(cls, value):
        Json.expectKeys(value, ("id", "revision", "persist", "turns"))
        if not isinstance(value["id"], str) or not value["id"]:
            raise ValueError("context document requires id")
        if type(value["revision"]) is not int or value["revision"] < 0:
            raise ValueError("context document requires a nonnegative revision")
        if not isinstance(value["turns"], list):
            raise ValueError("turns must be a list")
        context = cls()
        context.id = value["id"]
        context.revision = value["revision"]
        context.persist = PersistContext.fromJson(value["persist"])
        context.turns = [TurnContext.fromJson(turn) for turn in value["turns"]]
        context.validate()
        return context

    @classmethod
    def defaultDirectory(cls):
        from .configbuilder import EnvConfigBuilder
        directory = Path(EnvConfigBuilder.HOME_CONTEXTS)
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise ValueError(f"Context directory must be a directory: {directory}")
        return directory

    def save(self, directory=None):
        if directory is None:
            target_dir = self.defaultDirectory()
        else:
            if not isinstance(directory, (str, Path)):
                raise TypeError("Context directory must be a path")
            if isinstance(directory, str) and not directory.strip():
                raise ValueError("Context directory must not be empty")
            target_dir = Path(directory)
            if target_dir.is_symlink() or (target_dir.exists() and not target_dir.is_dir()):
                raise ValueError(f"Context directory must be a directory: {target_dir}")
        self.validate()
        identifier = self.id
        if (not isinstance(identifier, str) or not identifier or identifier in {".", ".."}
                or any(c in identifier for c in ("/", "\\", "\0"))):
            raise ValueError("Invalid context id")
        target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(target_dir, 0o700)
        path = target_dir / f"{identifier}.json"
        if os.path.lexists(path):
            if path.is_symlink() or not path.is_file():
                raise ValueError(f"Context target is not a regular file: {identifier}")
            existing = Json.readFile(path)
            Json.expectKeys(existing, ("id", "revision", "persist", "turns"))
            if existing["id"] != identifier:
                raise ValueError(f"Context id does not match its file: {identifier}")
            if type(existing["revision"]) is not int or existing["revision"] != self.revision:
                raise ValueError(
                    f"Context revision conflict for {identifier}: "
                    f"stored {existing['revision']}, current {self.revision}"
                )
        elif self.revision != 0:
            raise ValueError(f"Context revision conflict for {identifier}: file is missing")
        newRevision = self.revision + 1
        document = self.toJson()
        document["revision"] = newRevision
        Json.writeFile(path, document)
        self.revision = newRevision

    @classmethod
    def load(cls, id, directory=None):
        if directory is None:
            target_dir = cls.defaultDirectory()
        else:
            if not isinstance(directory, (str, Path)):
                raise TypeError("Context directory must be a path")
            if isinstance(directory, str) and not directory.strip():
                raise ValueError("Context directory must not be empty")
            target_dir = Path(directory)
            if target_dir.is_symlink() or (target_dir.exists() and not target_dir.is_dir()):
                raise ValueError(f"Context directory must be a directory: {target_dir}")
        if (not isinstance(id, str) or not id or id in {".", ".."}
                or any(c in id for c in ("/", "\\", "\0"))):
            raise ValueError("Invalid context id")
        path = target_dir / f"{id}.json"
        try:
            document = Json.readFile(path)
        except FileNotFoundError as error:
            raise FileNotFoundError(f"Context does not exist: {id}") from error
        if not isinstance(document, Mapping):
            raise ValueError(f"Context document must be a mapping: {id}")
        context = cls.fromJson(document)
        context.validate()
        if context.id != id:
            raise ValueError(f"Context id does not match its file: {id}")
        return context

    @classmethod
    def listContexts(cls, directory=None):
        if directory is None:
            target_dir = cls.defaultDirectory()
        else:
            if not isinstance(directory, (str, Path)):
                raise TypeError("Context directory must be a path")
            if isinstance(directory, str) and not directory.strip():
                raise ValueError("Context directory must not be empty")
            target_dir = Path(directory)
            if target_dir.is_symlink() or (target_dir.exists() and not target_dir.is_dir()):
                raise ValueError(f"Context directory must be a directory: {target_dir}")
        if not target_dir.exists():
            return []

        def isReadableContext(identifier):
            try:
                cls.load(identifier, target_dir)
                return True
            except (ValueError, OSError):
                return False

        return sorted(
            entry.stem for entry in target_dir.iterdir()
            if entry.is_file() and not entry.is_symlink() and entry.suffix == ".json"
            and isReadableContext(entry.stem)
        )
