"""Caller-owned persistent and ordered conversational context."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from copy import deepcopy
from enum import Enum
import json
import os
from pathlib import Path
from threading import Lock
from time import time_ns
from uuid import uuid4

from .misc import Json, JsonValue, Status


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
        self.tools = [] if tools is None else list(tools)
        self.skills = {} if skills is None else dict(skills)
        self.validate()

    @staticmethod
    def path(value: str | Path) -> Path:
        if not isinstance(value, (str, Path)):
            raise TypeError("path must be str or Path")
        return Path(value)

    @staticmethod
    def validateKeys(value, keys):
        if not isinstance(value, Mapping) or set(value) != set(keys):
            raise ValueError("invalid document fields")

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
        self.tools.extend(source.tools)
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
        cls.validateKeys(value, ("system", "instructions", "tools", "skills"))
        if not isinstance(value["instructions"], list) or not isinstance(value["tools"], list):
            raise ValueError("instructions and tools must be arrays")
        if not isinstance(value["skills"], dict):
            raise ValueError("skills must be an object")

        def decodeMaterial(entry):
            if isinstance(entry, str):
                return entry
            cls.validateKeys(entry, ("path",))
            if not isinstance(entry["path"], str):
                raise ValueError("path must be a string in JSON")
            return cls.path(entry["path"])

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
        self.parameters = self._copyJson(parameters)
        self.strict = strict
        self.defer_loading = defer_loading
        self.validate()

    @staticmethod
    def _copyJson(value):
        ToolCall.validateJsonValue(value)

        def copyValue(item):
            if isinstance(item, Mapping):
                return {key: copyValue(child) for key, child in item.items()}
            if isinstance(item, list):
                return [copyValue(child) for child in item]
            return item

        return copyValue(value)

    def validate(self):
        if any(value is not None and not isinstance(value, str) for value in (self.name, self.description)):
            raise ValueError("name and description must be strings or None")
        if self.parameters is not None:
            if not isinstance(self.parameters, Mapping):
                raise ValueError("parameters must be an object or None")
            ToolCall.validateJsonValue(self.parameters)
        if any(value is not None and type(value) is not bool for value in (self.strict, self.defer_loading)):
            raise ValueError("strict and defer_loading must be booleans or None")

    def toJson(self):
        self.validate()
        return {"name": self.name, "description": self.description, "parameters": self._copyJson(self.parameters),
                "strict": self.strict, "defer_loading": self.defer_loading}

    @classmethod
    def fromJson(cls, value):
        if isinstance(value, Mapping) and ("harness" in value or "custom" in value):
            return CustomToolDesc.fromJson(value)
        PersistContext.validateKeys(value, ("name", "description", "parameters", "strict", "defer_loading"))
        return cls(**value)


class CustomToolDesc(ToolDesc):
    def __init__(self, harness: str, custom: dict[str, JsonValue], *, name: str | None = None,
                 description: str | None = None, parameters: Mapping[str, JsonValue] | None = None,
                 strict: bool | None = None, defer_loading: bool | None = None):
        if not isinstance(custom, dict):
            raise ValueError("custom must be a dictionary")
        self.harness = harness
        self.custom = self._copyJson(custom)
        super().__init__(name, description, parameters, strict, defer_loading)

    def validate(self):
        super().validate()
        if not isinstance(self.harness, str) or not self.harness:
            raise ValueError("harness must be a nonempty string")
        if not isinstance(self.custom, dict):
            raise ValueError("custom must be a dictionary")
        ToolCall.validateJsonValue(self.custom)

    def toJson(self):
        return super().toJson() | {"harness": self.harness, "custom": self._copyJson(self.custom)}

    @classmethod
    def fromJson(cls, value):
        PersistContext.validateKeys(value, ("name", "description", "parameters", "strict", "defer_loading",
                                            "harness", "custom"))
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
        if issubclass(target, ToolCall):
            statuses = {status.name.lower(): status for status in Status}
            status = arguments.get("status")
            if not isinstance(status, str) or status not in statuses:
                raise ValueError("invalid tool status document")
            arguments["status"] = statuses[status]
        try:
            turn = target(**arguments)
        except TypeError as error:
            raise ValueError("invalid turn document") from error
        if turn.toJson() != value:
            raise ValueError("turn document is not canonical")
        return turn


class Prompt(TurnContext):
    def __init__(self, content, files=None, skills=None, *, id=None):
        super().__init__(id)
        self.content = content
        if files is not None and not isinstance(files, (list, tuple)):
            raise ValueError("files must be a sequence")
        self.files = [PersistContext.path(p) for p in (files or [])]
        if skills is not None and not isinstance(skills, list):
            raise ValueError("skills must be a list")
        self.skills = list(skills) if skills is not None else []
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.content, str) or not isinstance(self.files, list) or any(not isinstance(p, Path) for p in self.files):
            raise ValueError("invalid prompt")
        if not isinstance(self.skills, list) or any(not isinstance(s, str) or not s.strip() for s in self.skills):
            raise ValueError("skills must be a list of nonempty strings")

    @staticmethod
    def fromInput(value):
        if isinstance(value, Prompt):
            value.validate()
            return value
        if isinstance(value, str):
            return Prompt(value)
        if isinstance(value, tuple) and len(value) == 2 and isinstance(value[0], str) and isinstance(value[1], (list, tuple)):
            return Prompt(value[0], value[1])
        if (isinstance(value, tuple) and len(value) == 3 and isinstance(value[0], str)
                and isinstance(value[1], (list, tuple)) and isinstance(value[2], list)):
            return Prompt(*value)
        raise ValueError("prompt must be Prompt, string or (string, files[, skills])")

    def toJson(self):
        self.validate()
        return {"type": "prompt", "id": self.id, "content": self.content, "files": [str(p) for p in self.files], "skills": list(self.skills)}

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

    @staticmethod
    def validateJsonValue(value):
        def check(item):
            if item is None or type(item) in (str, bool, int):
                return
            if type(item) is float:
                json.dumps(item, allow_nan=False)
                return
            if isinstance(item, list):
                for v in item:
                    check(v)
                return
            if isinstance(item, Mapping) and all(isinstance(k, str) for k in item):
                for v in item.values():
                    check(v)
                return
            raise ValueError("value must be JSON")
        check(value)

    @abstractmethod
    def validate(self):
        super().validate()
        if not isinstance(self.call_id, str) or not self.call_id:
            raise ValueError("invalid tool identity")
        if not isinstance(self.status, Status):
            raise TypeError("tool status must be a Status member")
        if self.status.base() not in (Status.SUCCEEDED, Status.FAILED, Status.CANCELLED, Status.TIMEOUT,
                                      Status.UNSUPPORTED, Status.REJECTED):
            raise ValueError("tool status must be terminal")
        if self.error is not None and (not isinstance(self.error, str) or not self.error):
            raise ValueError("invalid tool error")
        if self.status is Status.SUCCEEDED and self.error is not None:
            raise ValueError("successful tool cannot have an error")

    @abstractmethod
    def toJson(self):
        self.validate()
        return {"id": self.id, "call_id": self.call_id, "status": self.status.name.lower(), "error": self.error}

class ReadToolCall(ToolCall):
    def __init__(self, call_id, status, path, content, truncated, offset=None, limit=None, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.path, self.offset, self.limit = PersistContext.path(path), offset, limit
        self.content, self.truncated = content, truncated
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.path, Path) or not isinstance(self.content, str) or type(self.truncated) is not bool:
            raise ValueError("invalid read result")
        if any(v is not None and (type(v) is not int or v < 0) for v in (self.offset, self.limit)):
            raise ValueError("invalid read range")

    def toJson(self):
        return super().toJson() | {"type": "read", "path": str(self.path), "offset": self.offset, "limit": self.limit,
                                  "content": self.content, "truncated": self.truncated}

class WriteToolCall(ToolCall):
    def __init__(self, call_id, status, path, content, existed=None, output="", error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.path, self.content, self.existed, self.output = PersistContext.path(path), content, existed, output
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
        self.path, self.line, self.before, self.after = PersistContext.path(path), line, before, after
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
        self.pattern, self.path, self.include = pattern, None if path is None else PersistContext.path(path), include
        if not isinstance(matches, (tuple, list)):
            raise ValueError("matches must be a sequence")
        self.matches, self.truncated = tuple(deepcopy(matches)), truncated
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.pattern, str) or (self.path is not None and not isinstance(self.path, Path)) or (self.include is not None and not isinstance(self.include, str)) or type(self.truncated) is not bool or not isinstance(self.matches, tuple) or any(not isinstance(m, Mapping) for m in self.matches):
            raise ValueError("invalid grep result")
        self.validateJsonValue(list(self.matches))

    def toJson(self):
        return super().toJson() | {"type": "grep", "pattern": self.pattern,
                                  "path": None if self.path is None else str(self.path),
                                  "include": self.include, "matches": deepcopy(list(self.matches)),
                                  "truncated": self.truncated}

class GlobToolCall(ToolCall):
    def __init__(self, call_id, status, pattern, path=None, matches=(), truncated=False, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        if not isinstance(matches, (tuple, list)):
            raise ValueError("matches must be a sequence")
        self.pattern, self.path = pattern, None if path is None else PersistContext.path(path)
        self.matches, self.truncated = tuple(PersistContext.path(p) for p in matches), truncated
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
    def __init__(self, call_id, status, agent_type, description, prompt, output="", session_id=None, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.agent_type, self.description, self.prompt = agent_type, description, prompt
        self.output, self.session_id = output, session_id
        self.validate()

    def validate(self):
        super().validate()
        if (not all(isinstance(v, str) for v in (self.agent_type, self.description, self.prompt, self.output))
                or (self.session_id is not None and not isinstance(self.session_id, str))):
            raise ValueError("invalid subagent result")

    def toJson(self):
        return super().toJson() | {"type": "subagent", "agent_type": self.agent_type, "description": self.description,
                                  "prompt": self.prompt, "output": self.output, "session_id": self.session_id}


class SkillToolCall(ToolCall):
    def __init__(self, call_id: str, status: Status, name: str, output: str,
                 directory: str | Path | None = None, error: str | None = None, *, id: str | None = None):
        super().__init__(call_id, status, error, id=id)
        self.name = name
        self.output = output
        self.directory = None if directory is None else PersistContext.path(directory)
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
        self.command, self.workdir, self.input = command, None if workdir is None else PersistContext.path(workdir), input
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
        self.request, self.response = deepcopy(request), deepcopy(response)
        self.validate()

    def validate(self):
        super().validate()
        if not isinstance(self.harness_name, str) or not self.harness_name or not isinstance(self.name, str) or not self.name or not isinstance(self.request, Mapping) or not isinstance(self.response, Mapping):
            raise ValueError("invalid custom tool")
        self.validateJsonValue(self.request)
        self.validateJsonValue(self.response)

    def toJson(self):
        return super().toJson() | {"type": "custom", "harness_name": self.harness_name, "name": self.name,
                                  "request": deepcopy(dict(self.request)),
                                  "response": deepcopy(dict(self.response))}

class AgentContext:
    def __init__(self, *, persist=None, turns=None):
        self.id = f"{time_ns() // 1_000_000}-{uuid4().hex[:6]}"
        self.revision = 0
        self.persist = PersistContext() if persist is None else persist
        self.turns = [] if turns is None else turns
        self.lock = Lock()
        self.validate()

    def fork(self) -> AgentContext:
        if not self.lock.acquire(blocking=False):
            raise RuntimeError("Cannot fork AgentContext while it is locked")
        try:
            self.validate()
            return AgentContext(
                persist=PersistContext.fromJson(self.persist.toJson()),
                turns=[TurnContext.fromJson(turn.toJson()) for turn in self.turns],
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
        PersistContext.validateKeys(value, ("id", "revision", "persist", "turns"))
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
            existing = self.load(identifier, target_dir)
            if existing.id != identifier:
                raise ValueError(f"Context id does not match its file: {identifier}")
            if existing.revision != self.revision:
                raise ValueError(
                    f"Context revision conflict for {identifier}: "
                    f"stored {existing.revision}, current {self.revision}"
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
