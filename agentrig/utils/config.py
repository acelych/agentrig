"""Runtime configuration values and owned execution resources."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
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
        ProviderConfig.validateName(self.provider)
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

    def __post_init__(self):
        ProviderConfig.validateName(self.name)
        try:
            object.__setattr__(self, "api_format", ApiFormat(self.api_format))
        except (TypeError, ValueError) as error:
            raise ValueError("Invalid provider api_format") from error
        ProviderConfig.validateGateway(self.gateway)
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
        object.__setattr__(self, "models", models)


class ProviderConfig:
    def __init__(self, providers=None):
        if providers is None:
            providers = {}
        if isinstance(providers, Mapping):
            entries = providers.items()
        elif isinstance(providers, Sequence) and not isinstance(providers, (str, bytes)):
            entries = ((spec.name, spec) for spec in providers if isinstance(spec, ProviderSpec))
            if any(not isinstance(spec, ProviderSpec) for spec in providers):
                raise ValueError("ProviderConfig providers must contain ProviderSpec values")
        else:
            raise ValueError("ProviderConfig providers must be a mapping or sequence")
        copy = {}
        for name, spec in entries:
            self.validateName(name)
            if not isinstance(spec, ProviderSpec):
                raise ValueError("Provider must be a ProviderSpec")
            if spec.name != name:
                raise ValueError("Provider mapping key and spec name differ")
            if name in copy:
                raise ValueError("Duplicate provider name")
            copy[name] = spec
        self._providers = MappingProxyType(copy)

    @staticmethod
    def validateName(value):
        if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Provider name must be nonempty and contain no whitespace or control characters")
        return value

    @staticmethod
    def validateGateway(value):
        if not isinstance(value, str) or not value or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in value):
            raise ValueError("Provider gateway must be an absolute HTTP or HTTPS URL")
        try:
            parts = urlsplit(value)
            port = parts.port
            if (parts.scheme not in {"http", "https"} or not parts.hostname or
                parts.username is not None or parts.password is not None or
                "?" in value or "#" in value or (port is not None and not 0 < port < 65536)):
                raise ValueError
        except ValueError:
            raise ValueError("Provider gateway must be an absolute HTTP or HTTPS URL without credentials, query or fragment") from None
        return value

    @property
    def providers(self):
        return self._providers

    def get(self, name):
        return self._providers.get(name)

    def require(self, name):
        try:
            return self._providers[name]
        except KeyError:
            raise KeyError(f"Provider is not configured: {name}") from None

    def names(self):
        return tuple(self._providers)

    def __eq__(self, other):
        return isinstance(other, ProviderConfig) and self.providers == other.providers


class HarnessConfig:
    def __init__(self, name, options=None):
        if not isinstance(name, str) or not name or name.strip() != name:
            raise ValueError("Harness name must be nonempty text")
        self._name = name
        self._options = self._freezeJson(self._plainOptions({} if options is None else options))

    @classmethod
    def _plainOptions(cls, value):
        if not isinstance(value, Mapping):
            raise ValueError("Harness options must be a JSON object")
        cls._checkJson(value)
        return cls._thawJson(value)

    @classmethod
    def _checkJson(cls, value):
        if value is None or isinstance(value, (bool, str, int)):
            return
        if isinstance(value, float) and math.isfinite(value):
            return
        if isinstance(value, Mapping):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise ValueError("Harness option keys must be strings")
                cls._checkJson(item)
            return
        if isinstance(value, (tuple, list)):
            for item in value:
                cls._checkJson(item)
            return
        raise ValueError("Harness options must contain JSON values")

    @classmethod
    def _thawJson(cls, value):
        if isinstance(value, Mapping):
            return {key: cls._thawJson(item) for key, item in value.items()}
        if isinstance(value, (tuple, list)):
            return [cls._thawJson(item) for item in value]
        return value

    @classmethod
    def _freezeJson(cls, value):
        if isinstance(value, Mapping):
            return MappingProxyType({key: cls._freezeJson(item) for key, item in value.items()})
        if isinstance(value, (tuple, list)):
            return tuple(cls._freezeJson(item) for item in value)
        return value

    @property
    def name(self):
        return self._name

    @property
    def options(self):
        return self._options


class EnvConfig:
    MODES = frozenset({"host", "sandbox"})

    def __init__(self, workspace=None, paths=(), env_vals=None, mode="host", *,
                 runtime_paths=None, owned_paths=(), home, home_contexts, home_cache):
        self._home = self._path(home, "home")
        self._home_contexts = self._path(home_contexts, "home_contexts")
        self._home_cache = self._path(home_cache, "home_cache")
        if self._home_contexts != self._home / "contexts" or self._home_cache != self._home / "cache":
            raise ValueError("EnvConfig home directories must be children of home")
        self._workspace = None if workspace is None else self._path(workspace, "workspace")
        self._runtime_workspace = self._workspace
        self._owns_workspace = False
        self._closed = False
        self._paths = self._normalizePaths(paths)
        self._runtime_paths = self._normalizePaths(paths if runtime_paths is None else runtime_paths)
        self._owned_paths = [self._path(path, "owned_paths entry") for path in owned_paths]
        grants = dict(self._runtime_paths)
        if len(set(self._owned_paths)) != len(self._owned_paths) or any(grants.get(path) is not True for path in self._owned_paths):
            raise ValueError("EnvConfig owned paths must be unique writable runtime paths")
        self._env_vals = MappingProxyType(self._normalizeEnvVals(env_vals))
        self._mode = self._modeValue(mode)
        self._env_lock = Lock()
        self._runtime_env_vals = dict(os.environ) if self._mode == "host" else {}
        self._runtime_env_vals.update(self._env_vals)

    @staticmethod
    def _path(value, name):
        if not isinstance(value, (str, Path)):
            raise TypeError(f"EnvConfig {name} must be a path")
        if isinstance(value, str) and not value.strip():
            raise ValueError(f"EnvConfig {name} must not be empty")
        return Path(value)

    @classmethod
    def _normalizePaths(cls, values):
        if not isinstance(values, (tuple, list)):
            raise ValueError("EnvConfig paths must be a sequence")
        result = []
        for entry in values:
            if not isinstance(entry, (tuple, list)) or len(entry) != 2 or type(entry[1]) is not bool:
                raise ValueError("EnvConfig paths entries must be (Path, bool) pairs")
            result.append((cls._path(entry[0], "paths entry"), entry[1]))
        return tuple(result)

    @staticmethod
    def _envName(value):
        if not isinstance(value, str) or not value or "=" in value or "\0" in value:
            raise ValueError("Environment names must be nonempty and contain no '=' or NUL")
        return value

    @staticmethod
    def _envValue(value):
        if not isinstance(value, str) or "\0" in value:
            raise ValueError("Environment values must be strings without NUL")
        return value

    @classmethod
    def _normalizeEnvVals(cls, values):
        if values is None:
            return {}
        if not isinstance(values, Mapping):
            raise ValueError("Environment must be a mapping")
        return {cls._envName(key): cls._envValue(value) for key, value in values.items()}

    @classmethod
    def _modeValue(cls, value):
        if not isinstance(value, str) or value not in cls.MODES:
            raise ValueError("EnvConfig mode must be host or sandbox")
        return value

    @property
    def home(self):
        return self._home

    @property
    def home_contexts(self):
        return self._home_contexts

    @property
    def home_cache(self):
        return self._home_cache

    @property
    def workspace(self):
        return self._workspace

    @property
    def runtime_workspace(self):
        if self._closed:
            raise RuntimeError("EnvConfig is closed")
        if self._runtime_workspace is None:
            self._runtime_workspace = Path(tempfile.mkdtemp(prefix="agent-workspace-"))
            self._owns_workspace = True
        return self._runtime_workspace

    @property
    def owns_workspace(self):
        return self._owns_workspace

    @property
    def paths(self):
        return self._paths

    @property
    def runtime_paths(self):
        return self._runtime_paths

    @property
    def owned_paths(self):
        return tuple(self._owned_paths)

    @property
    def env_vals(self):
        return self._env_vals

    @property
    def mode(self):
        return self._mode

    def runtime_env_vals(self):
        with self._env_lock:
            return MappingProxyType(dict(self._runtime_env_vals))

    def setEnv(self, key, value):
        self.updateEnv({self._envName(key): self._envValue(value)})

    def updateEnv(self, values):
        values = self._normalizeEnvVals(values)
        with self._env_lock:
            self._runtime_env_vals.update(values)

    def unsetEnv(self, key):
        key = self._envName(key)
        with self._env_lock:
            self._runtime_env_vals.pop(key, None)

    def _releaseResources(self):
        while self._owned_paths:
            path = self._owned_paths[-1]
            if path.exists() or path.is_symlink():
                shutil.rmtree(path)
            self._owned_paths.pop()
        if self._owns_workspace:
            shutil.rmtree(self._runtime_workspace)
            self._runtime_workspace = None
            self._owns_workspace = False
        self._closed = True

    def __del__(self):
        if getattr(self, "_owns_workspace", False) or getattr(self, "_owned_paths", ()):
            try:
                self._releaseResources()
            except Exception as error:
                warnings.warn(f"Failed to release Agent resources: {error}", ResourceWarning)


class AgentConfig:
    def __init__(self, *args, **kwargs):
        raise TypeError("Use AgentConfigBuilder")

    @classmethod
    def _create(cls, *, harness, provider_config, env, model):
        instance = object.__new__(cls)
        instance._harness = harness
        instance._provider_config = provider_config
        instance._env = env
        instance._model = model
        return instance

    @property
    def harness(self):
        return self._harness

    @property
    def provider_config(self):
        return self._provider_config

    @property
    def env(self):
        return self._env

    def model(self):
        return self._model

    def toBuilder(self):
        from .configbuilder import AgentConfigBuilder
        return AgentConfigBuilder(self)

    def close(self):
        """Release owned runtime resources; failed releases can be retried.

        An Agent owns the configuration it constructs. Standalone build callers
        own their configuration and must close it when finished.
        """
        self._env._releaseResources()

    def __enter__(self):
        self._env.runtime_workspace
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def __copy__(self):
        raise TypeError("Derive a builder instead of copying AgentConfig")

    def __deepcopy__(self, memo):
        raise TypeError("Derive a builder instead of copying AgentConfig")
