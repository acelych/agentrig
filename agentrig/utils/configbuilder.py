"""Static configuration builders, serialization, and provider discovery."""
from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import inspect
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import (AgentConfig, ApiFormat, EnvConfig,
                     HarnessConfig, ModelSpec,
                     ProviderConfig, ProviderSpec)

_UNSET = object()


class EnvConfigBuilder:
    HOME: Path = Path.home() / ".agents" / "agentrig"
    HOME_CONTEXTS: Path = HOME / "contexts"
    HOME_CACHE: Path = HOME / "cache"

    def __init__(self, root):
        self.root = root
        self._workspace = None
        self._paths = ()
        self._env_vals = {}
        self._mode = "host"

    @classmethod
    def home(cls, value=_UNSET):
        if value is _UNSET:
            return EnvConfig._path(cls.HOME, "home")
        home = EnvConfig._path(value, "home")
        cls.HOME = home
        cls.HOME_CONTEXTS = home / "contexts"
        cls.HOME_CACHE = home / "cache"
        return home

    def workspace(self, value=_UNSET):
        if value is _UNSET:
            return self._workspace
        self._workspace = None if value is None else EnvConfig._path(value, "workspace")
        return self.root

    def paths(self, value=_UNSET):
        if value is _UNSET:
            return self._paths
        self._paths = EnvConfig._normalizePaths(value)
        return self.root

    def env_vals(self, value=_UNSET):
        if value is _UNSET:
            return dict(self._env_vals)
        self._env_vals = EnvConfig._normalizeEnvVals(value)
        return self.root

    def mode(self, value=_UNSET):
        if value is _UNSET:
            return self._mode
        self._mode = EnvConfig._modeValue(value)
        return self.root


class ProviderConfigBuilder:
    _EFFORT_PROBE_VALUE = "__agentrig_probe__"
    _EFFORT_SUPPORTED_RE = re.compile(
        r"(?:supported\s+values\s+are|must\s+be\s+one\s+of|expected\s+one\s+of)\s*:\s*([^.\n]+)",
        re.IGNORECASE,
    )
    _EFFORT_TOKEN_RE = re.compile(r"['\"`]([^'\"`\s]+)['\"`]")

    def __init__(self, root):
        self.root = root
        self._providers = {}

    def providers(self, value=_UNSET):
        if value is _UNSET:
            return dict(self._providers)
        self._providers = dict(ProviderConfig(value).providers)
        return self.root

    @classmethod
    def _parseSupportedEfforts(cls, body):
        if not isinstance(body, str) or not body:
            return ()
        message = body
        param = ""
        try:
            document = json.loads(body)
        except ValueError:
            document = None
        if isinstance(document, dict) and isinstance(document.get("error"), dict):
            error = document["error"]
            if isinstance(error.get("message"), str):
                message = error["message"]
            if isinstance(error.get("param"), str):
                param = error["param"]
        if cls._EFFORT_PROBE_VALUE not in message and "effort" not in param.lower():
            return ()
        match = cls._EFFORT_SUPPORTED_RE.search(message)
        if match is None:
            return ()
        values = [
            token for token in cls._EFFORT_TOKEN_RE.findall(match.group(1))
            if token and token != cls._EFFORT_PROBE_VALUE
        ]
        return tuple(dict.fromkeys(values))

    @classmethod
    def _probeModelEfforts(cls, spec, model_name):
        gateway = spec.gateway.rstrip("/")
        if spec.api_format is ApiFormat.OPENAI:
            url = gateway + "/responses"
            payload = {
                "model": model_name,
                "input": "hi",
                "store": False,
                "reasoning": {"effort": cls._EFFORT_PROBE_VALUE},
            }
        else:
            url = gateway + "/chat/completions"
            payload = {
                "model": model_name,
                "messages": [{"role": "user", "content": "hi"}],
                "max_tokens": 1,
                "reasoning_effort": cls._EFFORT_PROBE_VALUE,
            }
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + spec.api_key,
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": "agentrig/0.1.0",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=10) as response:
                response.read(1024)
            return ()
        except HTTPError as error:
            if error.code not in (400, 422):
                return ()
            try:
                body = error.read(65536).decode("utf-8", "replace")
            except (OSError, ValueError):
                return ()
            return cls._parseSupportedEfforts(body)
        except (URLError, OSError, TimeoutError, ValueError):
            return ()

    @staticmethod
    def getProvidedModelList(spec, try_efforts=False):
        if not isinstance(spec, ProviderSpec):
            raise TypeError("Provider must be a ProviderSpec")
        if type(try_efforts) is not bool:
            raise TypeError("try_efforts must be a bool")
        request = Request(
            spec.gateway.rstrip("/") + "/models",
            headers={
                "Authorization": "Bearer " + spec.api_key,
                "Accept": "application/json",
                "User-Agent": "agentrig/0.1.0",
            },
        )
        try:
            with urlopen(request, timeout=30) as response:
                document = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            raise RuntimeError(f"Provider model discovery failed (HTTP {error.code})") from None
        except (URLError, OSError, TimeoutError) as error:
            raise RuntimeError("Provider model discovery failed: network error") from None
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
            raise ValueError("Provider model discovery returned invalid JSON") from None
        if not isinstance(document, dict) or not isinstance(document.get("data"), list):
            raise ValueError("Provider model discovery returned an invalid model list")
        model_names = []
        names = set()
        for item in document["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                raise ValueError("Provider model discovery returned an invalid model")
            if item["id"] in names:
                raise ValueError("Provider model discovery returned duplicate model names")
            names.add(item["id"])
            model_names.append(item["id"])
        if not try_efforts or not model_names:
            return tuple(ModelSpec(spec.name, spec.api_format, name) for name in model_names)
        with ThreadPoolExecutor(max_workers=min(8, len(model_names))) as executor:
            probed = list(executor.map(lambda name: ProviderConfigBuilder._probeModelEfforts(spec, name), model_names))
        return tuple(
            ModelSpec(spec.name, spec.api_format, name, efforts)
            for name, efforts in zip(model_names, probed)
        )

    @staticmethod
    def verified(spec, model=None):
        """Verify provider reachability and, if supplied, remote model identity.

        The models endpoint does not establish reasoning or transport capabilities.
        """
        if not isinstance(spec, ProviderSpec):
            raise TypeError("Provider must be a ProviderSpec")
        if model is not None and not isinstance(model, ModelSpec):
            raise ValueError("model must be a ModelSpec or None")
        models = ProviderConfigBuilder.getProvidedModelList(spec)
        if model is None:
            return True
        return any(candidate.provider == model.provider and candidate.api_format == model.api_format
                   and candidate.name == model.name
                   for candidate in models)


class HarnessConfigBuilder:
    def __init__(self, root):
        self.root = root
        self._name = "native"
        self._options = {}

    def name(self, value=_UNSET):
        if value is _UNSET:
            return self._name
        if isinstance(value, type):
            name = self._resolveFactory(value).name
        else:
            name = HarnessConfig(value).name
        if name != self._name:
            self._options = {}
        self._name = name
        return self.root

    def options(self, value=_UNSET):
        if value is _UNSET:
            return deepcopy(self._options)
        self._options = HarnessConfig._plainOptions(value)
        return self.root

    def default(self, target=None):
        factory = self._resolveFactory(target)
        candidate = AgentConfigBuilder(self.root)
        env = (candidate.env.workspace(), candidate.env.paths(),
               candidate.env.env_vals(), candidate.env.mode())
        factory.default(candidate)
        if env != (candidate.env.workspace(), candidate.env.paths(),
                   candidate.env.env_vals(), candidate.env.mode()):
            raise ValueError("Harness default cannot modify environment")
        if candidate.harness.name() != factory.name:
            raise ValueError("Harness default must select its factory name")
        providers = ProviderConfig(candidate.provider.providers()).providers
        model = candidate.model()
        if model is not None and not isinstance(model, ModelSpec):
            raise ValueError("Agent model must be a ModelSpec or None")
        harness = HarnessConfig(candidate.harness.name(), candidate.harness.options())
        options = candidate.harness.options()
        self.root.provider.providers(providers)
        self.root.model(model)
        self.root.harness.name(harness.name).harness.options(options)
        return self.root

    def _resolveFactory(self, target=None):
        from .. import harness
        from ..harness import HarnessFactory
        if target is None:
            target = self._name
        if not isinstance(target, (str, type)):
            raise TypeError("Harness target must be a name or HarnessFactory class")
        if isinstance(target, str):
            name = HarnessConfig(target).name
        else:
            if (target is HarnessFactory or not issubclass(target, HarnessFactory)
                    or inspect.isabstract(target)):
                raise TypeError("Harness target must be a concrete HarnessFactory")
            name = HarnessConfig(getattr(target, "name", None)).name
        matches = []
        for export in harness.__all__:
            candidate = getattr(harness, export)
            if (isinstance(candidate, type) and candidate is not HarnessFactory
                    and issubclass(candidate, HarnessFactory) and not inspect.isabstract(candidate)
                    and getattr(candidate, "name", None) == name):
                matches.append(candidate)
        if len(matches) != 1:
            raise ValueError(f"Expected one exported HarnessFactory for {name!r}; found {len(matches)}")
        if isinstance(target, type) and matches[0] is not target:
            raise ValueError("HarnessFactory class is not exported")
        return matches[0]


class AgentConfigBuilder:
    CONFIG_FILENAME = "config.json"

    def __init__(self, source=None):
        self._model = None
        self.env = EnvConfigBuilder(self)
        self.provider = ProviderConfigBuilder(self)
        self.harness = HarnessConfigBuilder(self)
        if isinstance(source, AgentConfigBuilder):
            self.env.workspace(source.env.workspace()).env.paths(source.env.paths()).env.env_vals(source.env.env_vals()).env.mode(source.env.mode())
            self.harness.name(source.harness.name()).harness.options(source.harness.options())
            self.provider.providers(source.provider.providers())
            self.model(source.model())
        elif isinstance(source, AgentConfig):
            self.env.workspace(source.env.workspace).env.paths(source.env.paths).env.env_vals(source.env.env_vals).env.mode(source.env.mode)
            self.harness.name(source.harness.name).harness.options(source.harness.options)
            self.provider.providers(source.provider_config.providers)
            self.model(source.model())
        elif source is not None:
            raise TypeError("Source must be an AgentConfigBuilder or AgentConfig")

    def model(self, value=_UNSET):
        if value is _UNSET:
            return self._model
        if value is not None and not isinstance(value, ModelSpec):
            raise ValueError("Agent model must be a ModelSpec or None")
        self._model = value
        return self

    def validate(self):
        HarnessConfig(self.harness.name(), self.harness.options())
        ProviderConfig(self.provider.providers())
        home = EnvConfig._path(EnvConfigBuilder.HOME, "home")
        contexts = EnvConfig._path(EnvConfigBuilder.HOME_CONTEXTS, "home_contexts")
        cache = EnvConfig._path(EnvConfigBuilder.HOME_CACHE, "home_cache")
        if contexts != home / "contexts" or cache != home / "cache":
            raise ValueError("EnvConfig home directories must be children of home")
        if self.env.workspace() is not None:
            EnvConfig._path(self.env.workspace(), "workspace")
        EnvConfig._normalizePaths(self.env.paths())
        EnvConfig._normalizeEnvVals(self.env.env_vals())
        EnvConfig._modeValue(self.env.mode())
        if self._model is not None and not isinstance(self._model, ModelSpec):
            raise ValueError("Agent model must be a ModelSpec or None")
        self.harness._resolveFactory().validate(self)

    def build(self):
        self.validate()
        factory = self.harness._resolveFactory()
        requested = EnvConfig._normalizePaths(self.env.paths())
        home = EnvConfig._path(EnvConfigBuilder.HOME, "home")
        contexts = EnvConfig._path(EnvConfigBuilder.HOME_CONTEXTS, "home_contexts")
        cache = EnvConfig._path(EnvConfigBuilder.HOME_CACHE, "home_cache")
        if self.env.mode() == "sandbox":
            from ..harness import RequiredPath
            declarations = factory.getRequiredPaths(self.env.env_vals(), cache)
            if not isinstance(declarations, (tuple, list)) or any(not isinstance(item, RequiredPath) for item in declarations):
                raise ValueError("HarnessFactory required paths must contain RequiredPath values")
            declarations = tuple(dict.fromkeys(declarations))
        else:
            declarations = ()
        required = tuple((item.path, item.writable) for item in declarations)
        ownership = {}
        for item in declarations:
            if item.path in ownership and ownership[item.path] != item.owned:
                raise ValueError(f"Conflicting path ownership: {item.path}")
            ownership[item.path] = item.owned
        grants = {}
        for path, writable in requested + required:
            if path in grants and grants[path] != writable:
                raise ValueError(f"Conflicting path permissions: {path}")
            grants[path] = writable
        owned = []
        env = None
        try:
            cache_root = cache.absolute().resolve(strict=False)
            for declaration in declarations:
                if not declaration.owned:
                    continue
                path = declaration.path
                actual = path.resolve(strict=False)
                if (path.exists() or path.is_symlink() or actual == cache_root
                        or not actual.is_relative_to(cache_root)
                        or any(item.is_symlink() for item in (path, *path.parents))):
                    raise ValueError("Product cache requires a non-symlink child directory")
                path.mkdir(parents=True, mode=0o700, exist_ok=False)
                owned.append(path)
                if path.is_symlink() or not path.is_dir():
                    raise ValueError("Product cache requires a directory")
            env = EnvConfig(self.env.workspace(), requested, self.env.env_vals(), self.env.mode(),
                            runtime_paths=tuple(grants.items()), owned_paths=owned, home=home,
                            home_contexts=contexts, home_cache=cache)
            env.runtime_workspace
            return AgentConfig._create(
                harness=HarnessConfig(self.harness.name(), self.harness.options()),
                provider_config=ProviderConfig(self.provider.providers()), env=env,
                model=self.model(),
            )
        except BaseException:
            if env is not None:
                env._releaseResources()
            else:
                for path in reversed(owned):
                    shutil.rmtree(path)
            raise

    @staticmethod
    def _objectPairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError(f"Duplicate configuration key: {key}")
            result[key] = value
        return result

    @staticmethod
    def _invalidConstant(value):
        raise ValueError(f"Invalid JSON constant: {value}")

    @staticmethod
    def _parseProviders(value):
        if not isinstance(value, Mapping):
            raise ValueError("provider_config must be a mapping")
        providers = {}
        for name, entry in value.items():
            if not isinstance(entry, Mapping) or set(entry) != {"api_format", "gateway", "api_key", "models"}:
                raise ValueError("Provider requires api_format, gateway, api_key and models")
            if not isinstance(entry["models"], list):
                raise ValueError("Provider models must be an array")
            providers[name] = ProviderSpec(name, entry["api_format"], entry["gateway"], entry["api_key"],
                                            tuple(ModelSpec.fromJson(item) for item in entry["models"]))
        return ProviderConfig(providers)

    @staticmethod
    def _providerDocument(providers):
        return {name: {"api_format": spec.api_format.value, "gateway": spec.gateway,
                       "api_key": spec.api_key, "models": [model.toJson() for model in spec.models]}
                for name, spec in providers.items()}

    @classmethod
    def _readJsonFile(cls, target):
        if target.is_symlink() or target.is_dir():
            raise ValueError(f"Configuration path must be a regular file: {target}")
        try:
            raw = target.read_bytes()
            return json.loads(raw.decode("utf-8"), object_pairs_hook=cls._objectPairs, parse_constant=cls._invalidConstant)
        except FileNotFoundError as error:
            raise FileNotFoundError(
                f"Agent configuration not found: {target}"
            ) from error
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("Agent configuration is invalid") from error

    @classmethod
    def _readDefaultDocument(cls, directory):
        document = cls._readJsonFile(directory / cls.CONFIG_FILENAME)
        allowed = {"provider_config", "default_harness", "default_model", "default_options"}
        if not isinstance(document, dict) or "provider_config" not in document or set(document) - allowed:
            raise ValueError("Invalid configuration fields")
        providers = cls._parseProviders(document["provider_config"])
        return providers, document

    @classmethod
    def default(cls):
        directory = EnvConfig._path(EnvConfigBuilder.HOME, "home")
        providers, document = cls._readDefaultDocument(directory)
        builder = cls()
        builder.provider.providers(providers.providers)
        builder._applyDefaults(document)
        return builder

    @classmethod
    def getProviderList(cls):
        directory = EnvConfig._path(EnvConfigBuilder.HOME, "home")
        providers, _ = cls._readDefaultDocument(directory)
        return list(providers.providers.values())

    @classmethod
    def _parseBlueprintEnv(cls, value):
        fields = {"workspace", "paths", "env_vals", "mode"}
        if not isinstance(value, Mapping) or set(value) != fields:
            raise ValueError("Configuration env requires workspace, paths, env_vals and mode")
        workspace_raw = value["workspace"]
        if workspace_raw is not None and not isinstance(workspace_raw, str):
            raise ValueError("Configuration env.workspace must be a string or null")
        workspace = None if workspace_raw is None else EnvConfig._path(workspace_raw, "workspace")
        paths_raw = value["paths"]
        if not isinstance(paths_raw, list):
            raise ValueError("Configuration env.paths must be an array")
        paths = []
        for entry in paths_raw:
            if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], str) or type(entry[1]) is not bool:
                raise ValueError("Configuration env.paths entries must be [path, writable] pairs")
            paths.append((EnvConfig._path(entry[0], "paths entry"), entry[1]))
        env_vals_raw = value["env_vals"]
        if not isinstance(env_vals_raw, Mapping):
            raise ValueError("Configuration env.env_vals must be an object")
        env_vals = EnvConfig._normalizeEnvVals(env_vals_raw)
        mode = EnvConfig._modeValue(value["mode"])
        return workspace, tuple(paths), env_vals, mode

    @classmethod
    def load(cls, path):
        target = EnvConfig._path(path, "path")
        document = cls._readJsonFile(target)
        if not isinstance(document, dict) or set(document) != {"env", "harness", "provider_config", "model"}:
            raise ValueError("Invalid configuration fields")
        workspace, paths, env_vals, mode = cls._parseBlueprintEnv(document["env"])
        harness_doc = document["harness"]
        if not isinstance(harness_doc, Mapping) or set(harness_doc) != {"name", "options"}:
            raise ValueError("Configuration harness requires name and options")
        harness = HarnessConfig(harness_doc["name"], harness_doc["options"])
        providers = cls._parseProviders(document["provider_config"])
        model_raw = document["model"]
        model = None if model_raw is None else ModelSpec.fromJson(model_raw)
        builder = cls()
        builder.env.workspace(workspace).env.paths(paths).env.env_vals(env_vals).env.mode(mode)
        builder.harness.name(harness.name).harness.options(harness_doc["options"])
        builder.provider.providers(providers.providers)
        builder.model(model)
        return builder

    def _applyDefaults(self, values):
        if "default_harness" in values:
            value = values["default_harness"]
            self.harness.name("native" if value is None else value)
        if "default_model" in values:
            value = values["default_model"]
            self.model(None if value is None else ModelSpec.fromJson(value))
        if "default_options" in values:
            value = values["default_options"]
            self.harness.options({} if value is None else value)

    @classmethod
    def _writeAtomicJson(cls, target, document):
        data = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        target.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary = tempfile.mkstemp(prefix=".agentrig-", dir=target.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def save(self, path):
        target = EnvConfig._path(path, "path")
        if target.is_symlink() or target.is_dir():
            raise ValueError(f"Configuration path must be a regular file: {target}")
        workspace = None if self.env.workspace() is None else EnvConfig._path(self.env.workspace(), "workspace")
        paths = EnvConfig._normalizePaths(self.env.paths())
        env_vals = EnvConfig._normalizeEnvVals(self.env.env_vals())
        mode = EnvConfig._modeValue(self.env.mode())
        harness = HarnessConfig(self.harness.name(), self.harness.options())
        provider_config = ProviderConfig(self.provider.providers())
        model = self.model()
        if model is not None and not isinstance(model, ModelSpec):
            raise ValueError("Agent model must be a ModelSpec or None")
        document = {
            "env": {
                "workspace": None if workspace is None else str(workspace),
                "paths": [[str(entry_path), writable] for entry_path, writable in paths],
                "env_vals": env_vals,
                "mode": mode,
            },
            "harness": {
                "name": harness.name,
                "options": self.harness.options(),
            },
            "provider_config": self._providerDocument(provider_config.providers),
            "model": None if model is None else model.toJson(),
        }
        self._writeAtomicJson(target, document)
