"""Caller-owned persistent and ordered conversational context."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from copy import deepcopy
from enum import Enum
import json
import os
from pathlib import Path
import tempfile
from threading import Lock
from uuid import uuid4


class SystemContext:
    def __init__(self, meta="", tools="", skills=None):
        self.meta = meta
        self.tools = tools
        if skills is not None and not isinstance(skills, Mapping):
            raise ValueError("skills must be a mapping")
        self.skills = {}
        for name, pair in (skills or {}).items():
            if not isinstance(pair, (tuple, list)) or len(pair) != 2:
                raise ValueError("skill must contain cue and path")
            self.skills[name] = (pair[0], self._path(pair[1]))
        self._validate()

    @staticmethod
    def _path(value):
        if not isinstance(value, (str, Path)):
            raise TypeError("path must be str or Path")
        return Path(value)

    @staticmethod
    def _keys(value, keys):
        if not isinstance(value, Mapping) or set(value) != set(keys):
            raise ValueError("invalid document fields")

    def _validate(self):
        if not isinstance(self.meta, str) or not isinstance(self.tools, str):
            raise ValueError("meta and tools must be strings")
        if not isinstance(self.skills, Mapping):
            raise ValueError("skills must be a mapping")
        for name, pair in self.skills.items():
            if (not isinstance(name, str) or not name or
                not isinstance(pair, tuple) or len(pair) != 2 or
                not isinstance(pair[0], str) or not isinstance(pair[1], Path)):
                raise ValueError("invalid skill")

    def toJson(self):
        self._validate()
        return {"meta": self.meta, "tools": self.tools,
                "skills": {name: [cue, str(path)] for name, (cue, path) in self.skills.items()}}

    @classmethod
    def fromJson(cls, value):
        cls._keys(value, ("meta", "tools", "skills"))
        if not isinstance(value["skills"], dict):
            raise ValueError("skills must be an object")
        for pair in value["skills"].values():
            if not isinstance(pair, list) or len(pair) != 2 or not isinstance(pair[1], str):
                raise ValueError("invalid skill document")
        return cls(value["meta"], value["tools"], value["skills"])


class ProjectContext:
    def __init__(self, texts=None, files=None):
        if texts is not None and not isinstance(texts, list):
            raise ValueError("texts must be a list")
        if files is not None and not isinstance(files, list):
            raise ValueError("files must be a list")
        self.texts = list(texts) if texts is not None else []
        self.files = [SystemContext._path(p) for p in (files if files is not None else ["AGENTS.md", "CLAUDE.md"])]
        self._validate()

    def _validate(self):
        if not isinstance(self.texts, list) or any(not isinstance(t, str) for t in self.texts):
            raise ValueError("texts must be a list of strings")
        if not isinstance(self.files, list) or any(not isinstance(p, Path) for p in self.files):
            raise ValueError("files must be a list of paths")

    def toJson(self):
        self._validate()
        return {"texts": list(self.texts), "files": [str(p) for p in self.files]}

    @classmethod
    def fromJson(cls, value):
        SystemContext._keys(value, ("texts", "files"))
        if not isinstance(value["files"], list) or any(not isinstance(p, str) for p in value["files"]):
            raise ValueError("files must be a list of strings")
        return cls(value["texts"], value["files"])


class PersistContext:
    def __init__(self, system=None, project=None):
        self.system = SystemContext() if system is None else system
        self.project = ProjectContext() if project is None else project
        self._validate()

    def _validate(self):
        if not isinstance(self.system, SystemContext) or not isinstance(self.project, ProjectContext):
            raise ValueError("persist requires system and project contexts")
        self.system._validate()
        self.project._validate()

    def toJson(self):
        self._validate()
        return {"system": self.system.toJson(), "project": self.project.toJson()}

    @classmethod
    def fromJson(cls, value):
        SystemContext._keys(value, ("system", "project"))
        return cls(SystemContext.fromJson(value["system"]), ProjectContext.fromJson(value["project"]))


class ReasoningState(str, Enum):
    FULL = "full"
    SUMMARY = "summary"
    UNAVAILABLE = "unavailable"


class ToolStatus(str, Enum):
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    REJECTED = "rejected"


class TurnContext(ABC):
    def __init__(self, id=None):
        self.id = uuid4().hex if id is None else id

    @abstractmethod
    def _validate(self):
        if not isinstance(self.id, str) or not self.id:
            raise ValueError("turn id must be a nonempty string")

    @abstractmethod
    def toJson(self):
        raise NotImplementedError

    @staticmethod
    def fromJson(value):
        if not isinstance(value, Mapping) or not isinstance(value.get("type"), str):
            raise ValueError("turn document requires type")
        if not isinstance(value.get("id"), str) or not value["id"]:
            raise ValueError("turn document requires id")
        types = {"prompt": Prompt, "reasoning": Reasoning, "answer": Answer,
                 "read": ReadToolCall, "write": WriteToolCall, "edit": EditToolCall, "grep": GrepToolCall,
                 "glob": GlobToolCall, "bash": BashToolCall, "webfetch": WebFetchToolCall,
                 "subagent": SubagentToolCall, "custom": CustomToolCall}
        kind = value["type"]
        if kind not in types:
            raise ValueError("unknown turn type")
        return types[kind]._fromJson(value)


class Prompt(TurnContext):
    def __init__(self, content, files=None, skills=None, *, id=None):
        super().__init__(id)
        self.content = content
        if files is not None and not isinstance(files, (list, tuple)):
            raise ValueError("files must be a sequence")
        self.files = [SystemContext._path(p) for p in (files or [])]
        if skills is not None and not isinstance(skills, list):
            raise ValueError("skills must be a list")
        self.skills = list(skills) if skills is not None else []
        self._validate()

    def _validate(self):
        super()._validate()
        if not isinstance(self.content, str) or not isinstance(self.files, list) or any(not isinstance(p, Path) for p in self.files):
            raise ValueError("invalid prompt")
        if not isinstance(self.skills, list) or any(not isinstance(s, str) or not s.strip() for s in self.skills):
            raise ValueError("skills must be a list of nonempty strings")

    def validate(self):
        self._validate()

    @staticmethod
    def fromInput(value):
        if isinstance(value, Prompt):
            value._validate()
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
        self._validate()
        return {"type": "prompt", "id": self.id, "content": self.content, "files": [str(p) for p in self.files], "skills": list(self.skills)}

    @classmethod
    def _fromJson(cls, value):
        SystemContext._keys(value, ("type", "id", "content", "files", "skills"))
        if not isinstance(value["files"], list) or any(not isinstance(p, str) for p in value["files"]):
            raise ValueError("invalid prompt files")
        if not isinstance(value["skills"], list):
            raise ValueError("invalid prompt skills")
        return cls(value["content"], value["files"], value["skills"], id=value["id"])


class Reasoning(TurnContext):
    def __init__(self, state, content=None, *, id=None):
        super().__init__(id)
        self.state = ReasoningState(state)
        self.content = content
        self._validate()

    def _validate(self):
        super()._validate()
        if not isinstance(self.state, ReasoningState) or (self.content is not None and not isinstance(self.content, str)):
            raise ValueError("invalid reasoning")

    def toJson(self):
        self._validate()
        return {"type": "reasoning", "id": self.id, "state": self.state.value, "content": self.content}

    @classmethod
    def _fromJson(cls, value):
        SystemContext._keys(value, ("type", "id", "state", "content"))
        return cls(value["state"], value["content"], id=value["id"])


class Answer(TurnContext):
    def __init__(self, content, *, id=None):
        super().__init__(id)
        self.content = content
        self._validate()

    def _validate(self):
        super()._validate()
        if not isinstance(self.content, str):
            raise ValueError("answer content must be a string")

    def toJson(self):
        self._validate()
        return {"type": "answer", "id": self.id, "content": self.content}

    @classmethod
    def _fromJson(cls, value):
        SystemContext._keys(value, ("type", "id", "content"))
        return cls(value["content"], id=value["id"])


class ToolCall(TurnContext, ABC):
    def __init__(self, call_id, status, error, *, id=None):
        super().__init__(id)
        self.call_id = call_id
        self.status = ToolStatus(status)
        self.error = error

    @abstractmethod
    def _validate(self):
        super()._validate()
        if not isinstance(self.call_id, str) or not self.call_id or not isinstance(self.status, ToolStatus):
            raise ValueError("invalid tool identity or status")
        if self.error is not None and (not isinstance(self.error, str) or not self.error):
            raise ValueError("invalid tool error")
        if self.status == ToolStatus.SUCCEEDED and self.error is not None:
            raise ValueError("successful tool cannot have an error")

    def _document(self, kind, fields):
        self._validate()
        return {"type": kind, "id": self.id, "call_id": self.call_id,
                "status": self.status.value, "error": self.error, **fields}

    @classmethod
    def _parse(cls, value, fields):
        SystemContext._keys(value, ("type", "id", "call_id", "status", "error", *fields))
        return {key: value[key] for key in fields}, {"id": value["id"], "call_id": value["call_id"], "status": value["status"], "error": value["error"]}


class ReadToolCall(ToolCall):
    def __init__(self, call_id, status, path, content, truncated, offset=None, limit=None, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.path, self.offset, self.limit = SystemContext._path(path), offset, limit
        self.content, self.truncated = content, truncated
        self._validate()

    def _validate(self):
        super()._validate()
        if not isinstance(self.path, Path) or not isinstance(self.content, str) or type(self.truncated) is not bool:
            raise ValueError("invalid read result")
        if any(v is not None and (type(v) is not int or v < 0) for v in (self.offset, self.limit)):
            raise ValueError("invalid read range")

    def toJson(self):
        return self._document("read", {"path": str(self.path), "offset": self.offset, "limit": self.limit, "content": self.content, "truncated": self.truncated})

    @classmethod
    def _fromJson(cls, value):
        fields, common = cls._parse(value, ("path", "offset", "limit", "content", "truncated"))
        if not isinstance(fields["path"], str):
            raise ValueError("invalid path")
        return cls(**common, **fields)


class WriteToolCall(ToolCall):
    def __init__(self, call_id, status, path, content, existed=None, output="", error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.path, self.content, self.existed, self.output = SystemContext._path(path), content, existed, output
        self._validate()

    def _validate(self):
        super()._validate()
        if not isinstance(self.path, Path) or not isinstance(self.content, str) or (self.existed is not None and type(self.existed) is not bool) or not isinstance(self.output, str):
            raise ValueError("invalid write result")

    def toJson(self):
        return self._document("write", {"path": str(self.path), "content": self.content, "existed": self.existed, "output": self.output})

    @classmethod
    def _fromJson(cls, value):
        fields, common = cls._parse(value, ("path", "content", "existed", "output"))
        if not isinstance(fields["path"], str):
            raise ValueError("invalid path")
        return cls(**common, **fields)


class EditToolCall(ToolCall):
    def __init__(self, call_id, status, path, line, before, after, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.path, self.line, self.before, self.after = SystemContext._path(path), line, before, after
        self._validate()

    def _validate(self):
        super()._validate()
        if not isinstance(self.path, Path) or type(self.line) is not int or self.line < 1 or not isinstance(self.before, str) or not isinstance(self.after, str):
            raise ValueError("invalid edit")

    def toJson(self):
        return self._document("edit", {"path": str(self.path), "line": self.line, "before": self.before, "after": self.after})

    @classmethod
    def _fromJson(cls, value):
        fields, common = cls._parse(value, ("path", "line", "before", "after"))
        if not isinstance(fields["path"], str):
            raise ValueError("invalid path")
        return cls(**common, **fields)


class GrepToolCall(ToolCall):
    def __init__(self, call_id, status, pattern, matches, truncated, path=None, include=None, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.pattern, self.path, self.include = pattern, None if path is None else SystemContext._path(path), include
        if not isinstance(matches, (tuple, list)):
            raise ValueError("matches must be a sequence")
        self.matches, self.truncated = tuple(deepcopy(matches)), truncated
        self._validate()

    def _validate(self):
        super()._validate()
        if not isinstance(self.pattern, str) or (self.path is not None and not isinstance(self.path, Path)) or (self.include is not None and not isinstance(self.include, str)) or type(self.truncated) is not bool or not isinstance(self.matches, tuple) or any(not isinstance(m, Mapping) for m in self.matches):
            raise ValueError("invalid grep result")
        CustomToolCall._jsonValue(list(self.matches))

    def toJson(self):
        return self._document("grep", {"pattern": self.pattern, "path": None if self.path is None else str(self.path), "include": self.include, "matches": deepcopy(list(self.matches)), "truncated": self.truncated})

    @classmethod
    def _fromJson(cls, value):
        fields, common = cls._parse(value, ("pattern", "path", "include", "matches", "truncated"))
        if (fields["path"] is not None and not isinstance(fields["path"], str)) or not isinstance(fields["matches"], list):
            raise ValueError("invalid grep document")
        return cls(**common, **fields)


class GlobToolCall(ToolCall):
    def __init__(self, call_id, status, pattern, path=None, matches=(), truncated=False, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        if not isinstance(matches, (tuple, list)):
            raise ValueError("matches must be a sequence")
        self.pattern, self.path = pattern, None if path is None else SystemContext._path(path)
        self.matches, self.truncated = tuple(SystemContext._path(p) for p in matches), truncated
        self._validate()

    def _validate(self):
        super()._validate()
        if not isinstance(self.pattern, str) or (self.path is not None and not isinstance(self.path, Path)) or not isinstance(self.matches, tuple) or any(not isinstance(p, Path) for p in self.matches) or type(self.truncated) is not bool:
            raise ValueError("invalid glob result")

    def toJson(self):
        return self._document("glob", {"pattern": self.pattern, "path": None if self.path is None else str(self.path), "matches": [str(p) for p in self.matches], "truncated": self.truncated})

    @classmethod
    def _fromJson(cls, value):
        fields, common = cls._parse(value, ("pattern", "path", "matches", "truncated"))
        if (fields["path"] is not None and not isinstance(fields["path"], str)) or not isinstance(fields["matches"], list) or any(not isinstance(p, str) for p in fields["matches"]):
            raise ValueError("invalid glob document")
        return cls(**common, **fields)


class WebFetchToolCall(ToolCall):
    def __init__(self, call_id, status, url, format=None, content="", content_type=None, truncated=False, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.url, self.format, self.content, self.content_type, self.truncated = url, format, content, content_type, truncated
        self._validate()

    def _validate(self):
        super()._validate()
        if not isinstance(self.url, str) or not isinstance(self.content, str) or (self.format is not None and not isinstance(self.format, str)) or (self.content_type is not None and not isinstance(self.content_type, str)) or type(self.truncated) is not bool:
            raise ValueError("invalid web fetch result")

    def toJson(self):
        return self._document("webfetch", {"url": self.url, "format": self.format, "content": self.content, "content_type": self.content_type, "truncated": self.truncated})

    @classmethod
    def _fromJson(cls, value):
        fields, common = cls._parse(value, ("url", "format", "content", "content_type", "truncated"))
        return cls(**common, **fields)


class SubagentToolCall(ToolCall):
    def __init__(self, call_id, status, agent_type, description, prompt, output="", task_id=None, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.agent_type, self.description, self.prompt, self.output, self.task_id = agent_type, description, prompt, output, task_id
        self._validate()

    def _validate(self):
        super()._validate()
        if not all(isinstance(v, str) for v in (self.agent_type, self.description, self.prompt, self.output)) or (self.task_id is not None and not isinstance(self.task_id, str)):
            raise ValueError("invalid subagent result")

    def toJson(self):
        return self._document("subagent", {"agent_type": self.agent_type, "description": self.description, "prompt": self.prompt, "output": self.output, "task_id": self.task_id})

    @classmethod
    def _fromJson(cls, value):
        fields, common = cls._parse(value, ("agent_type", "description", "prompt", "output", "task_id"))
        return cls(**common, **fields)


class BashToolCall(ToolCall):
    def __init__(self, call_id, status, command, stdout, stderr, workdir=None, input=None, exit_code=None, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.command, self.workdir, self.input = command, None if workdir is None else SystemContext._path(workdir), input
        self.exit_code, self.stdout, self.stderr = exit_code, stdout, stderr
        self._validate()

    def _validate(self):
        super()._validate()
        if not all(isinstance(v, str) for v in (self.command, self.stdout, self.stderr)) or (self.workdir is not None and not isinstance(self.workdir, Path)) or (self.input is not None and not isinstance(self.input, str)) or (self.exit_code is not None and type(self.exit_code) is not int):
            raise ValueError("invalid bash result")

    def toJson(self):
        return self._document("bash", {"command": self.command, "workdir": None if self.workdir is None else str(self.workdir), "input": self.input, "exit_code": self.exit_code, "stdout": self.stdout, "stderr": self.stderr})

    @classmethod
    def _fromJson(cls, value):
        fields, common = cls._parse(value, ("command", "workdir", "input", "exit_code", "stdout", "stderr"))
        if fields["workdir"] is not None and not isinstance(fields["workdir"], str):
            raise ValueError("invalid workdir")
        return cls(**common, **fields)


class CustomToolCall(ToolCall):
    def __init__(self, call_id, status, harness_name, name, request, response, error=None, *, id=None):
        super().__init__(call_id, status, error, id=id)
        self.harness_name, self.name = harness_name, name
        self.request, self.response = deepcopy(request), deepcopy(response)
        self._validate()

    @staticmethod
    def _jsonValue(value):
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

    def _validate(self):
        super()._validate()
        if not isinstance(self.harness_name, str) or not self.harness_name or not isinstance(self.name, str) or not self.name or not isinstance(self.request, Mapping) or not isinstance(self.response, Mapping):
            raise ValueError("invalid custom tool")
        self._jsonValue(self.request)
        self._jsonValue(self.response)

    def toJson(self):
        return self._document("custom", {"harness_name": self.harness_name, "name": self.name, "request": deepcopy(dict(self.request)), "response": deepcopy(dict(self.response))})

    @classmethod
    def _fromJson(cls, value):
        fields, common = cls._parse(value, ("harness_name", "name", "request", "response"))
        return cls(**common, **fields)


class AgentContext:
    def __init__(self, id=None, *, revision=0, persist=None, turns=None):
        self.id = uuid4().hex if id is None else id
        self.revision = revision
        self.persist = PersistContext() if persist is None else persist
        self.turns = [] if turns is None else turns
        self._run_lock = Lock()
        self.validate()

    def setRevision(self, value):
        if type(value) is not int or value < 0:
            raise ValueError("revision must be a nonnegative integer")
        self.revision = value

    def validate(self):
        if not isinstance(self.id, str) or not self.id or type(self.revision) is not int or self.revision < 0:
            raise ValueError("invalid context identity or revision")
        if not isinstance(self.persist, PersistContext) or not isinstance(self.turns, list):
            raise ValueError("invalid context contents")
        self.persist._validate()
        seen = set()
        for turn in self.turns:
            if not isinstance(turn, TurnContext):
                raise ValueError("turns must contain TurnContext")
            turn._validate()
            if turn.id in seen:
                raise ValueError("duplicate turn id")
            seen.add(turn.id)

    def toJson(self):
        self.validate()
        return {"id": self.id, "revision": self.revision, "persist": self.persist.toJson(), "turns": [turn.toJson() for turn in self.turns]}

    @classmethod
    def fromJson(cls, value):
        SystemContext._keys(value, ("id", "revision", "persist", "turns"))
        if not isinstance(value["id"], str) or not value["id"]:
            raise ValueError("context document requires id")
        if not isinstance(value["turns"], list):
            raise ValueError("turns must be a list")
        return cls(value["id"], revision=value["revision"], persist=PersistContext.fromJson(value["persist"]), turns=[TurnContext.fromJson(t) for t in value["turns"]])

    @staticmethod
    def _directory(value):
        if not isinstance(value, (str, Path)):
            raise TypeError("Context directory must be a path")
        if isinstance(value, str) and not value.strip():
            raise ValueError("Context directory must not be empty")
        directory = Path(value)
        if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
            raise ValueError(f"Context directory must be a directory: {directory}")
        return directory

    @classmethod
    def defaultDirectory(cls):
        from .configbuilder import EnvConfigBuilder
        return cls._directory(EnvConfigBuilder.HOME_CONTEXTS)

    @staticmethod
    def _validateContextId(identifier):
        if (not isinstance(identifier, str) or not identifier or identifier in {".", ".."}
                or any(c in identifier for c in ("/", "\\", "\0"))):
            raise ValueError("Invalid context id")
        return identifier

    @classmethod
    def _contextPath(cls, directory, identifier):
        return directory / f"{cls._validateContextId(identifier)}.json"

    @staticmethod
    def _requireRegularFile(path, identifier):
        if path.is_symlink():
            raise ValueError(f"Context must not be a symlink: {identifier}")
        if not path.exists():
            raise FileNotFoundError(f"Context does not exist: {identifier}")
        if not path.is_file():
            raise ValueError(f"Context is not a regular file: {identifier}")

    @staticmethod
    def _readDocument(path, identifier):
        try:
            raw = path.read_bytes()
        except FileNotFoundError as error:
            raise FileNotFoundError(f"Context does not exist: {identifier}") from error
        try:
            document = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError(f"Context is not valid JSON: {identifier}") from error
        if not isinstance(document, Mapping):
            raise ValueError(f"Context document must be a mapping: {identifier}")
        return document

    @staticmethod
    def _publish(path, directory, document):
        payload = json.dumps(
            document, ensure_ascii=False, indent=2, allow_nan=False,
        ) + "\n"
        descriptor, temporary = tempfile.mkstemp(
            prefix=".context-", suffix=".tmp", dir=directory,
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except BaseException:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass
            raise

    def save(self, directory=None):
        target_dir = self.defaultDirectory() if directory is None else self._directory(directory)
        if not self._run_lock.acquire(blocking=False):
            raise RuntimeError("Cannot save context while it is in use")
        try:
            self.validate()
            identifier = self._validateContextId(self.id)
            target_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(target_dir, 0o700)
            path = target_dir / f"{identifier}.json"
            if os.path.lexists(path):
                if path.is_symlink() or not path.is_file():
                    raise ValueError(f"Context target is not a regular file: {identifier}")
                existing = self.fromJson(self._readDocument(path, identifier))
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
            self._publish(path, target_dir, document)
            self.setRevision(newRevision)
        finally:
            self._run_lock.release()

    @classmethod
    def load(cls, id, directory=None):
        target_dir = cls.defaultDirectory() if directory is None else cls._directory(directory)
        path = cls._contextPath(target_dir, id)
        cls._requireRegularFile(path, id)
        document = cls._readDocument(path, id)
        context = cls.fromJson(document)
        context.validate()
        if context.id != id:
            raise ValueError(f"Context id does not match its file: {id}")
        return context

    @classmethod
    def _isReadableContext(cls, directory, identifier):
        try:
            cls.load(identifier, directory)
            return True
        except (ValueError, OSError):
            return False

    @classmethod
    def listContexts(cls, directory=None):
        target_dir = cls.defaultDirectory() if directory is None else cls._directory(directory)
        if not target_dir.exists():
            return []
        return sorted(
            entry.stem for entry in target_dir.iterdir()
            if entry.is_file() and not entry.is_symlink() and entry.suffix == ".json"
            and cls._isReadableContext(target_dir, entry.stem)
        )
