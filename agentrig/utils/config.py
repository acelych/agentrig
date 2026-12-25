"""Runtime configuration values and owned execution resources."""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from enum import Enum
import math
import os
from pathlib import Path
import shutil
import tempfile
from threading import Lock
from types import MappingProxyType
from urllib.parse import urlsplit
import warnings


class ApiFormat(str, Enum):
    OPENAI = "openai"
    OPENAI_COMPATIBLE = "openai-compatible"

    def isContextOverflow(self, code: object = None, message: object = None) -> bool:
        if self in (ApiFormat.OPENAI, ApiFormat.OPENAI_COMPATIBLE):
            codes = ("context_length_exceeded", "context_window_exceeded")
            markers = (
                "context_length_exceeded",
                "context_window_exceeded",
                "maximum context length",
                "context length exceeded",
                "context window exceeded",
                "exceeds the context window",
                "exceeds the maximum context",
            )
        else:
            return False
        if isinstance(code, str) and code.strip().lower() in codes:
            return True
        if isinstance(message, str):
            lowered = message.lower()
            return any(marker in lowered for marker in markers)
        return False


@dataclass(frozen=True)
class ModelSpec:
    provider: str
    api_format: ApiFormat
    name: str
    efforts: tuple[str, ...] = ()
    effort: str | None = None
    context_window: int | None = None
    max_tokens: int | None = None

    def __post_init__(self):
        if not isinstance(self.provider, str) or not self.provider or any(
                c.isspace() or ord(c) < 32 or ord(c) == 127 for c in self.provider):
            raise ValueError("Provider name must be nonempty and contain no whitespace or control characters")
        try:
            object.__setattr__(self, "api_format", ApiFormat(self.api_format))
        except (ValueError, TypeError) as error:
            raise ValueError("Invalid model api_format") from error
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("Model name must be a nonempty string")
        if not isinstance(self.efforts, (tuple, list)):
            raise ValueError("Model efforts must be a sequence")
        efforts = tuple(self.efforts)
        if any(not isinstance(item, str) or not item.strip() for item in efforts):
            raise ValueError("Model efforts must be nonempty strings")
        if len(set(efforts)) != len(efforts):
            raise ValueError("Model efforts must be unique")
        object.__setattr__(self, "efforts", efforts)
        if self.effort is not None and (not isinstance(self.effort, str) or self.effort not in efforts):
            raise ValueError("Model effort must belong to efforts")
        for name in ("context_window", "max_tokens"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value <= 0):
                raise ValueError(f"Model {name} must be a positive integer or None")

    def selectEffort(self, effort):
        return replace(self, effort=effort)

    def format(self):
        return f"{self.provider}/{self.name}" + (f" ({self.effort})" if self.effort is not None else "")

    def toJson(self):
        return {"provider": self.provider, "api_format": self.api_format.value,
                "name": self.name, "efforts": list(self.efforts), "effort": self.effort,
                "context_window": self.context_window, "max_tokens": self.max_tokens}

    @classmethod
    def fromJson(cls, value):
        fields = {"provider", "api_format", "name", "efforts", "effort", "context_window", "max_tokens"}
        if not isinstance(value, Mapping) or set(value) != fields or not isinstance(value["efforts"], list):
            raise ValueError("ModelSpec requires exactly seven fields and an efforts array")
        return cls(**value)


@dataclass(frozen=True)
class ProviderSpec:
    name: str
    api_format: ApiFormat
    gateway: str
    api_key: str = field(repr=False)
    models: tuple[ModelSpec, ...] = ()
    headers: Mapping[str, str] = field(default_factory=lambda: MappingProxyType({}), repr=False)

    def __post_init__(self):
        if not isinstance(self.name, str) or not self.name or any(
                c.isspace() or ord(c) < 32 or ord(c) == 127 for c in self.name):
            raise ValueError("Provider name must be nonempty and contain no whitespace or control characters")
        try:
            object.__setattr__(self, "api_format", ApiFormat(self.api_format))
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid provider api_format") from error
        if not isinstance(self.gateway, str) or not self.gateway or any(
                c.isspace() or ord(c) < 32 or ord(c) == 127 for c in self.gateway):
            raise ValueError("Provider gateway must be an absolute HTTP or HTTPS URL")
        try:
            parts = urlsplit(self.gateway)
            port = parts.port
            if (parts.scheme not in {"http", "https"} or not parts.hostname or
                parts.username is not None or parts.password is not None or
                "?" in self.gateway or "#" in self.gateway or (port is not None and not 0 < port < 65536)):
                raise ValueError
        except ValueError:
            raise ValueError("Provider gateway must be an absolute HTTP or HTTPS URL without credentials, query or fragment") from None
        if (not isinstance(self.api_key, str) or not self.api_key.strip()
                or any(ord(char) < 32 or ord(char) == 127 for char in self.api_key)):
            raise ValueError("Provider api_key must be a nonempty string")
        if not isinstance(self.models, (tuple, list)):
            raise ValueError("Provider models must be a sequence")
        models = tuple(self.models)
        if any(not isinstance(model, ModelSpec) for model in models):
            raise ValueError("Provider models must contain ModelSpec values")
        if len({model.name for model in models}) != len(models):
            raise ValueError("Duplicate model name")
        if any(model.provider != self.name for model in models):
            raise ValueError("Provider and model provider differ")
        if any(model.api_format != self.api_format for model in models):
            raise ValueError("Provider and model api_format differ")
        if not isinstance(self.headers, Mapping):
            raise ValueError("Provider headers must be a mapping")
        reserved = {"authorization", "content-type", "host", "content-length"}
        normalized = {}
        seen_names = set()
        for key, value in self.headers.items():
            if (not isinstance(key, str) or not key
                    or any(ord(char) <= 32 or ord(char) >= 127 or char in '():<>@,;:\\"/[]?={}' for char in key)):
                raise ValueError("Provider header names must be valid HTTP tokens")
            lowered = key.lower()
            if lowered in reserved:
                raise ValueError(f"Provider header is reserved: {key}")
            if lowered in seen_names:
                raise ValueError(f"Duplicate provider header: {key}")
            if (not isinstance(value, str)
                    or any((ord(char) < 32 and char != "\t") or ord(char) == 127 for char in value)):
                raise ValueError("Provider header values must be strings without control characters")
            seen_names.add(lowered)
            normalized[key] = value
        object.__setattr__(self, "models", models)
        object.__setattr__(self, "headers", MappingProxyType(normalized))

    def toJson(self):
        return {
            "name": self.name,
            "api_format": self.api_format.value,
            "gateway": self.gateway,
            "api_key": self.api_key,
            "models": [model.toJson() for model in self.models],
            "headers": dict(self.headers),
        }

    @classmethod
    def fromJson(cls, value):
        required = {"name", "api_format", "gateway", "api_key", "models"}
        allowed = required | {"headers"}
        if (not isinstance(value, Mapping) or not required <= set(value)
                or set(value) - allowed or not isinstance(value["models"], list)):
            raise ValueError("ProviderSpec requires name, api_format, gateway, api_key and a models array")
        headers = value.get("headers", {})
        if not isinstance(headers, Mapping):
            raise ValueError("ProviderSpec headers must be an object")
        return cls(value["name"], value["api_format"], value["gateway"], value["api_key"],
                   tuple(ModelSpec.fromJson(model) for model in value["models"]), headers)


class ProviderConfig:
    def __init__(self, spec=None, model=None):
        if spec is not None and not isinstance(spec, ProviderSpec):
            raise ValueError("ProviderConfig spec must be a ProviderSpec or None")
        if model is not None and not isinstance(model, ModelSpec):
            raise ValueError("ProviderConfig model must be a ModelSpec or None")
        if spec is not None and model is not None:
            if spec.name != model.provider:
                raise ValueError("Provider and model provider differ")
            if spec.api_format != model.api_format:
                raise ValueError("Provider and model api_format differ")
        self.spec = spec
        self.model = model

    @staticmethod
    def validateName(value):
        ModelSpec(value, ApiFormat.OPENAI, "m")
        return value

    @staticmethod
    def validateGateway(value):
        ProviderSpec("p", ApiFormat.OPENAI, value, "k")
        return value

    def __eq__(self, other):
        return isinstance(other, ProviderConfig) and self.spec == other.spec and self.model == other.model


class HarnessConfig:
    def __init__(self, name, options=None, *,
                 auto_compact=None, auto_prune=None, allow_commands=None,
                 allow_web=None, allow_subagents=None):
        if not isinstance(name, str) or not name or name.strip() != name:
            raise ValueError("Harness name must be nonempty text")
        for field_name, field_value in (
            ("auto_compact", auto_compact),
            ("auto_prune", auto_prune),
            ("allow_commands", allow_commands),
            ("allow_web", allow_web),
            ("allow_subagents", allow_subagents),
        ):
            if field_value is not None and type(field_value) is not bool:
                raise ValueError(f"Harness {field_name} must be a boolean or None")
        value = {} if options is None else options
        if not isinstance(value, Mapping):
            raise ValueError("Harness options must be a JSON object")
        def freeze(item):
            if item is None or isinstance(item, (bool, str, int)):
                return item
            if isinstance(item, float) and math.isfinite(item):
                return item
            if isinstance(item, Mapping):
                if any(not isinstance(key, str) for key in item):
                    raise ValueError("Harness option keys must be strings")
                return MappingProxyType({key: freeze(entry) for key, entry in item.items()})
            if isinstance(item, (tuple, list)):
                return tuple(freeze(entry) for entry in item)
            raise ValueError("Harness options must contain JSON values")
        self.name = name
        self.options = freeze(value)
        self.auto_compact = auto_compact
        self.auto_prune = auto_prune
        self.allow_commands = allow_commands
        self.allow_web = allow_web
        self.allow_subagents = allow_subagents


class CliToolConfig:
    """Owned CLI assembly plan and socket directory; ``paths`` are additions to env paths."""

    def __init__(self, tools=None, socket_dir=None, env_vals=None, paths=()):
        tools = {} if tools is None else tools
        env_vals = {} if env_vals is None else env_vals
        if not isinstance(tools, Mapping) or not isinstance(env_vals, Mapping):
            raise TypeError("CliToolConfig tools and env_vals must be mappings")
        if socket_dir is not None and not isinstance(socket_dir, Path):
            raise TypeError("CliToolConfig socket_dir must be a Path or None")
        if bool(tools) != (socket_dir is not None):
            raise ValueError("CliToolConfig socket_dir is required if and only if tools are declared")
        self.tools = MappingProxyType(dict(tools))
        self.socket_dir = socket_dir
        self.env_vals = MappingProxyType(dict(env_vals))
        self.paths = tuple(paths)
        self._closed = False

    def close(self) -> None:
        if self.socket_dir is not None:
            try:
                self.socket_dir.rmdir()
            except FileNotFoundError:
                pass
            self.socket_dir = None
        self._closed = True

    def __del__(self) -> None:
        if getattr(self, "socket_dir", None) is not None:
            try:
                self.close()
            except Exception as error:
                warnings.warn(f"Failed to release CLI tool socket directory: {error}", ResourceWarning)


class EnvConfig:
    def __init__(self, workspace=None, paths=(), env_vals=None, mode="host", *,
                 owned_paths=(), home, home_contexts, home_cache):
        for name, value in (("home", home), ("home_contexts", home_contexts),
                            ("home_cache", home_cache)):
            if not isinstance(value, (str, Path)):
                raise TypeError(f"EnvConfig {name} must be a path")
            if isinstance(value, str) and not value.strip():
                raise ValueError(f"EnvConfig {name} must not be empty")
        normalized_home = Path(home)
        normalized_contexts = Path(home_contexts)
        normalized_cache = Path(home_cache)
        if normalized_contexts != normalized_home / "contexts" or normalized_cache != normalized_home / "cache":
            raise ValueError("EnvConfig home directories must be children of home")
        if workspace is not None:
            if not isinstance(workspace, (str, Path)):
                raise TypeError("EnvConfig workspace must be a path")
            if isinstance(workspace, str) and not workspace.strip():
                raise ValueError("EnvConfig workspace must not be empty")
        if not isinstance(paths, (tuple, list)):
            raise ValueError("EnvConfig paths must be a sequence")
        normalized_paths = []
        for entry in paths:
            if not isinstance(entry, (tuple, list)) or len(entry) != 2 or type(entry[1]) is not bool:
                raise ValueError("EnvConfig paths entries must be (Path, bool) pairs")
            path = entry[0]
            if not isinstance(path, (str, Path)) or isinstance(path, str) and not path.strip():
                raise ValueError("EnvConfig paths entry must be a path")
            normalized_paths.append((Path(path), entry[1]))
        effective_paths = tuple(normalized_paths)
        normalized_owned = []
        for path in owned_paths:
            if not isinstance(path, (str, Path)) or isinstance(path, str) and not path.strip():
                raise ValueError("EnvConfig owned_paths entry must be a path")
            normalized_owned.append(Path(path))
        grants = dict(effective_paths)
        if len(set(normalized_owned)) != len(normalized_owned) or any(grants.get(path) is not True for path in normalized_owned):
            raise ValueError("EnvConfig owned paths must be unique writable paths")
        if not isinstance(mode, str) or mode not in {"host", "sandbox"}:
            raise ValueError("EnvConfig mode must be host or sandbox")
        self._env_lock = Lock()
        self._env_vals = dict(os.environ)
        if env_vals is not None:
            self.updateEnv(env_vals)
        # Allocate the workspace only after validation and other fallible preparation.
        effective_workspace = (Path(tempfile.mkdtemp(prefix="agent-workspace-"))
                               if workspace is None else Path(workspace))
        self.home = normalized_home
        self.home_contexts = normalized_contexts
        self.home_cache = normalized_cache
        self.workspace = effective_workspace
        self.owns_workspace = workspace is None
        self.paths = effective_paths
        self.owned_paths = tuple(normalized_owned)
        self.mode = mode
        self._closed = False

    def getEnv(self):
        with self._env_lock:
            return MappingProxyType(dict(self._env_vals))

    def setEnv(self, key, value):
        self.updateEnv({key: value})

    def updateEnv(self, values):
        if not isinstance(values, Mapping):
            raise ValueError("Environment must be a mapping")
        copy = {}
        for key, value in values.items():
            if not isinstance(key, str) or not key or "=" in key or "\0" in key:
                raise ValueError("Environment names must be nonempty and contain no '=' or NUL")
            if not isinstance(value, str) or "\0" in value:
                raise ValueError("Environment values must be strings without NUL")
            copy[key] = value
        with self._env_lock:
            self._env_vals.update(copy)

    def unsetEnv(self, key):
        if not isinstance(key, str) or not key or "=" in key or "\0" in key:
            raise ValueError("Environment names must be nonempty and contain no '=' or NUL")
        with self._env_lock:
            self._env_vals.pop(key, None)

    def copyWorkspace(self, destination: str | Path) -> Path | None:
        """Copy this EnvConfig's owned workspace to ``destination``."""
        if not isinstance(destination, (str, Path)):
            raise TypeError("copyWorkspace destination must be a path")
        if isinstance(destination, str) and not destination.strip():
            raise ValueError("copyWorkspace destination must not be empty")
        if self._closed:
            raise RuntimeError("Cannot copy workspace for a closed EnvConfig")
        if not self.owns_workspace or self.workspace is None:
            warnings.warn(
                "copyWorkspace has no effect for a caller-provided workspace",
                stacklevel=2,
            )
            return None
        workspace = self.workspace
        if not workspace.is_dir():
            warnings.warn(
                "copyWorkspace has no owned workspace to export",
                stacklevel=2,
            )
            return None
        target = Path(destination)
        resolved_source = workspace.resolve()
        resolved_target = target.resolve()
        if resolved_target == resolved_source or resolved_target.is_relative_to(resolved_source):
            raise ValueError("copyWorkspace destination must not be inside the workspace")
        if resolved_source.is_relative_to(resolved_target):
            raise ValueError("copyWorkspace destination must not contain the workspace")
        existing = target.exists()
        if existing and not target.is_dir():
            raise NotADirectoryError(target)
        shutil.copytree(workspace, target, dirs_exist_ok=existing, symlinks=True)
        return target

    def close(self):
        while self.owned_paths:
            path = self.owned_paths[-1]
            if path.exists() or path.is_symlink():
                shutil.rmtree(path)
            self.owned_paths = self.owned_paths[:-1]
        if self.owns_workspace:
            if self.workspace is not None and (self.workspace.exists() or self.workspace.is_symlink()):
                shutil.rmtree(self.workspace)
            self.workspace = None
            self.owns_workspace = False
        self._closed = True

    def __del__(self):
        if (getattr(self, "owns_workspace", False) or getattr(self, "owned_paths", ())):
            try:
                self.close()
            except Exception as error:
                warnings.warn(f"Failed to release Agent resources: {error}", ResourceWarning)


class AgentConfig:
    def __init__(self, *, harness, provider, env, builder, clits=None):
        from .configbuilder import AgentConfigBuilder
        if not isinstance(harness, HarnessConfig):
            raise TypeError("AgentConfig harness must be a HarnessConfig")
        if not isinstance(provider, ProviderConfig):
            raise TypeError("AgentConfig provider must be a ProviderConfig")
        if not isinstance(env, EnvConfig):
            raise TypeError("AgentConfig env must be an EnvConfig")
        if clits is None:
            clits = CliToolConfig()
        if not isinstance(clits, CliToolConfig):
            raise TypeError("AgentConfig clits must be a CliToolConfig")
        if not isinstance(builder, AgentConfigBuilder):
            raise TypeError("AgentConfig builder must be an AgentConfigBuilder")
        self.harness = HarnessConfig(
            harness.name, harness.options,
            auto_compact=harness.auto_compact,
            auto_prune=harness.auto_prune,
            allow_commands=harness.allow_commands,
            allow_web=harness.allow_web,
            allow_subagents=harness.allow_subagents,
        )
        self.provider = ProviderConfig(provider.spec, provider.model)
        self.env = env
        self.clits = clits
        self.builder = AgentConfigBuilder(builder)

    def close(self):
        """Release owned runtime resources; failed releases can be retried.

        An Agent owns the configuration it constructs. Standalone build callers
        own their configuration and must close it when finished.
        """
        self.clits.close()
        self.env.close()

    def __enter__(self):
        if self.env._closed or self.clits._closed:
            raise RuntimeError("Cannot enter a closed AgentConfig")
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False
