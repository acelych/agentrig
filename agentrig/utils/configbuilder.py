"""Static configuration builders, publication, and provider discovery."""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import inspect
import json
import os
from pathlib import Path
import tempfile
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import (AgentConfig, AgentConfigConflict, AgentConfigRequestError,
                     ApiFormat, EnvConfig, HarnessConfig, ModelSpec,
                     ProviderConfig, ProviderSpec)

_UNSET = object()


class EnvConfigBuilder:
    def __init__(self, root):
        self._root = root
        self._workspace = None
        self._paths = ()
        self._env_vals = {}
        self._mode = "host"

    def workspace(self, value=_UNSET):
        if value is _UNSET:
            return self._workspace
        self._workspace = None if value is None else EnvConfig._path(value, "workspace")
        return self._root

    def paths(self, value=_UNSET):
        if value is _UNSET:
            return self._paths
        self._paths = EnvConfig._normalizePaths(value)
        return self._root

    def env_vals(self, value=_UNSET):
        if value is _UNSET:
            return dict(self._env_vals)
        self._env_vals = EnvConfig._normalizeEnvVals(value)
        return self._root

    def mode(self, value=_UNSET):
        if value is _UNSET:
            return self._mode
        self._mode = EnvConfig._modeValue(value)
        return self._root


class ProviderConfigBuilder:
    def __init__(self, root):
        self._root = root
        self._providers = {}

    def providers(self, value=_UNSET):
        if value is _UNSET:
            return dict(self._providers)
        self._providers = dict(ProviderConfig(value).providers)
        return self._root

    @staticmethod
    def getProvidedModelList(provider, api_format, gateway, api_key):
        ProviderConfig.validateName(provider)
        spec = ProviderSpec(api_format, gateway, api_key)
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
        result = []
        names = set()
        for item in document["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                raise ValueError("Provider model discovery returned an invalid model")
            if item["id"] in names:
                raise ValueError("Provider model discovery returned duplicate model names")
            names.add(item["id"])
            result.append(ModelSpec(provider, spec.api_format, item["id"]))
        return tuple(result)

    @staticmethod
    def verified(provider, api_format, gateway, api_key, model=None):
        """Verify provider reachability and, if supplied, remote model identity.

        The models endpoint does not establish reasoning or transport capabilities.
        """
        if model is not None and not isinstance(model, ModelSpec):
            raise ValueError("model must be a ModelSpec or None")
        models = ProviderConfigBuilder.getProvidedModelList(provider, api_format, gateway, api_key)
        if model is None:
            return True
        return any(candidate.provider == model.provider and candidate.api_format == model.api_format
                   and candidate.name == model.name
                   for candidate in models)


class HarnessConfigBuilder:
    def __init__(self, root):
        self._root = root
        self._name = "native"
        self._options = {}

    def name(self, value=_UNSET):
        if value is _UNSET:
            return self._name
        name = HarnessConfig(value).name
        if name != self._name:
            self._options = {}
        self._name = name
        return self._root

    def options(self, value=_UNSET):
        if value is _UNSET:
            return deepcopy(self._options)
        self._options = HarnessConfig._plainOptions(value)
        return self._root

    def factory(self):
        from .. import harness
        from ..harness import HarnessFactory
        matches = []
        for export in harness.__all__:
            candidate = getattr(harness, export)
            if (isinstance(candidate, type) and candidate is not HarnessFactory
                    and issubclass(candidate, HarnessFactory) and not inspect.isabstract(candidate)
                    and getattr(candidate, "name", None) == self._name):
                matches.append(candidate)
        if len(matches) != 1:
            raise ValueError(f"Expected one exported HarnessFactory for {self._name!r}; found {len(matches)}")
        return matches[0]


class AgentConfigBuilder:
    CONFIG_FILENAME = "config.json"
    CONTEXTS_DIRECTORY = "contexts"

    @staticmethod
    def adapterDirectory(root=None):
        if root is None:
            return Path.home() / ".agents" / "agentrig"
        if not isinstance(root, (str, Path)):
            raise TypeError("Agent directory root must be a path")
        if isinstance(root, str) and not root.strip():
            raise ValueError("Agent directory root must not be empty")
        return Path(root)

    def __init__(self, source=None):
        self._adapter_home = self.adapterDirectory()
        self._revision = None
        self._published_document = None
        self._model = None
        self.env = EnvConfigBuilder(self)
        self.provider = ProviderConfigBuilder(self)
        self.harness = HarnessConfigBuilder(self)
        if isinstance(source, AgentConfigBuilder):
            self._adapter_home = source.directory()
            self.env.workspace(source.env.workspace()).env.paths(source.env.paths()).env.env_vals(source.env.env_vals()).env.mode(source.env.mode())
            self.harness.name(source.harness.name()).harness.options(source.harness.options())
            self.provider.providers(source.provider.providers())
            self.model(source.model())
        elif isinstance(source, AgentConfig):
            self._adapter_home = source.contextDirectory().parent
            self.env.workspace(source.env.workspace).env.paths(source.env.paths).env.env_vals(source.env.env_vals).env.mode(source.env.mode)
            self.harness.name(source.harness.name).harness.options(source.harness.options)
            self.provider.providers(source.provider_config.providers)
            self.model(source.model())
        elif source is not None:
            raise TypeError("Source must be an AgentConfigBuilder or AgentConfig")

    @property
    def revision(self):
        return self._revision

    def directory(self):
        return self._adapter_home

    def publishedDocument(self):
        """Return a detached copy of the last loaded or published document, if any.

        Builder edits do not change this snapshot. Independently constructed
        and derived builders do not inherit publication identity or a snapshot.
        """
        return deepcopy(self._published_document)

    def contextDirectory(self):
        return self._adapter_home / self.CONTEXTS_DIRECTORY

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
        EnvConfig._normalizePaths(self.env.paths())
        EnvConfig._normalizeEnvVals(self.env.env_vals())
        EnvConfig._modeValue(self.env.mode())
        if self._model is not None and not isinstance(self._model, ModelSpec):
            raise ValueError("Agent model must be a ModelSpec or None")
        self.harness.factory().validate(self)

    def build(self):
        self.validate()
        factory = self.harness.factory()
        requested = EnvConfig._normalizePaths(self.env.paths())
        required = EnvConfig._normalizePaths(factory.getRequiredPaths(self.env.env_vals()))
        grants = {}
        for path, writable in requested + required:
            if path in grants and grants[path] != writable:
                raise ValueError(f"Conflicting path permissions: {path}")
            grants[path] = writable
        env = EnvConfig(self.env.workspace(), requested, self.env.env_vals(), self.env.mode(), runtime_paths=tuple(grants.items()))
        try:
            env.runtime_workspace
            return AgentConfig._create(self.directory(), harness=HarnessConfig(self.harness.name(), self.harness.options()),
                                       provider_config=ProviderConfig(self.provider.providers()), env=env, model=self.model())
        except BaseException:
            env._releaseResources()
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
            providers[name] = ProviderSpec(entry["api_format"], entry["gateway"], entry["api_key"],
                                           tuple(ModelSpec.fromJson(item) for item in entry["models"]))
        return ProviderConfig(providers)

    @staticmethod
    def _providerDocument(providers):
        return {name: {"api_format": spec.api_format.value, "gateway": spec.gateway,
                       "api_key": spec.api_key, "models": [model.toJson() for model in spec.models]}
                for name, spec in providers.items()}

    @classmethod
    def loadFrom(cls, root=None):
        return cls._loadDocument(root)[0]

    @classmethod
    def _loadDocument(cls, root=None):
        directory = cls.adapterDirectory(root)
        config_file = directory / cls.CONFIG_FILENAME
        try:
            raw = config_file.read_bytes()
            document = json.loads(raw.decode("utf-8"), object_pairs_hook=cls._objectPairs, parse_constant=cls._invalidConstant)
        except FileNotFoundError as error:
            raise FileNotFoundError(
                f"Agent configuration not found: {config_file}"
            ) from error
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("Agent configuration is invalid") from error
        allowed = {"provider_config", "revision", "default_harness", "default_model", "default_options"}
        if not isinstance(document, dict) or not {"provider_config", "revision"} <= set(document) or set(document) - allowed:
            raise ValueError("Invalid configuration fields")
        if type(document["revision"]) is not int or document["revision"] < 0:
            raise ValueError("Configuration revision must be a nonnegative integer")
        builder = cls()
        builder._adapter_home = directory
        builder.provider.providers(cls._parseProviders(document["provider_config"]).providers)
        builder._applyDefaults(document)
        builder._revision = document["revision"]
        builder._published_document = deepcopy(document)
        return builder, document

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

    @staticmethod
    def _checkExpectedRevision(value, required=False):
        if value is None and not required:
            return
        if type(value) is not int or value < 0:
            raise ValueError("expectedRevision must be a nonnegative integer")

    @classmethod
    @contextmanager
    def _publicationLock(cls, directory):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
        descriptor = os.open(directory / ".config.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            os.fchmod(descriptor, 0o600)
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise AgentConfigConflict("Configuration locked by another writer") from error
            yield
        finally:
            os.close(descriptor)

    def _snapshot(self):
        return (self.directory(), self.revision, self.env.workspace(), self.env.paths(), self.env.env_vals(),
                self.env.mode(), self.harness.name(), self.harness.options(), self.provider.providers(), self.model())

    def _checkCandidate(self, callback):
        ProviderConfig(self.provider.providers())
        HarnessConfig(self.harness.name(), self.harness.options())
        if self.model() is not None and not isinstance(self.model(), ModelSpec):
            raise ValueError("Invalid default model")
        if callback is None:
            return
        if not callable(callback):
            raise TypeError("validateCandidate must be callable")
        candidate = AgentConfigBuilder(self)
        candidate._revision = self._revision
        before = candidate._snapshot()
        callback(candidate)
        if candidate._snapshot() != before:
            raise ValueError("validateCandidate must not modify the candidate")

    def _publishDocument(self, revision, defaults=None):
        document = {"provider_config": self._providerDocument(self.provider.providers()),
                    "default_harness": self.harness.name(),
                    "default_model": None if self.model() is None else self.model().toJson(),
                    "default_options": self.harness.options(), "revision": revision}
        if defaults is not None:
            for key in ("default_harness", "default_model", "default_options"):
                document.pop(key)
                if key in defaults:
                    document[key] = deepcopy(defaults[key])
        data = json.dumps(document, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        descriptor, temporary = tempfile.mkstemp(prefix=".config-", dir=self.directory())
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                os.fchmod(stream.fileno(), 0o600)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.directory() / self.CONFIG_FILENAME)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        self._revision = revision
        self._published_document = deepcopy(document)

    @classmethod
    def createFrom(cls, root, sections, *, validateCandidate=None):
        directory = cls.adapterDirectory(root)
        allowed = {"provider_config", "default_harness", "default_model", "default_options"}
        if not isinstance(sections, Mapping) or "provider_config" not in sections or set(sections) - allowed:
            raise AgentConfigRequestError("invalid configuration sections")
        sections = deepcopy(dict(sections))
        candidate = cls()
        candidate._adapter_home = directory
        candidate.provider.providers(cls._parseProviders(sections["provider_config"]).providers)
        candidate._applyDefaults(sections)
        with cls._publicationLock(directory):
            if (directory / cls.CONFIG_FILENAME).exists():
                raise AgentConfigConflict("Configuration already exists")
            candidate._checkCandidate(validateCandidate)
            candidate._publishDocument(0, sections)
        return candidate

    @classmethod
    def updateFrom(cls, root, patch, *, expectedRevision, validateCandidate=None):
        directory = cls.adapterDirectory(root)
        cls._checkExpectedRevision(expectedRevision, required=True)
        allowed = {"provider_config", "default_harness", "default_model", "default_options"}
        if not isinstance(patch, Mapping) or not patch or set(patch) - allowed or ("provider_config" in patch and not isinstance(patch["provider_config"], Mapping)):
            raise AgentConfigRequestError("invalid configuration patch")
        patch = deepcopy(dict(patch))
        with cls._publicationLock(directory):
            current, document = cls._loadDocument(directory)
            if current.revision != expectedRevision:
                raise AgentConfigConflict("Configuration revision conflict")
            providers = cls._providerDocument(current.provider.providers())
            for name, value in patch.get("provider_config", {}).items():
                if value is None:
                    if name not in providers:
                        raise ValueError("Provider does not exist")
                    del providers[name]
                else:
                    providers[name] = deepcopy(value)
            current.provider.providers(cls._parseProviders(providers).providers)
            previous_name = current.harness.name()
            current._applyDefaults(patch)
            current._checkCandidate(validateCandidate)
            defaults = {key: document[key] for key in ("default_harness", "default_model", "default_options") if key in document}
            if current.harness.name() != previous_name and "default_options" not in patch:
                defaults.pop("default_options", None)
            defaults.update({key: patch[key] for key in ("default_harness", "default_model", "default_options") if key in patch})
            current._publishDocument(current.revision + 1, defaults)
        return current

    def saveTo(self, root=None, *, expectedRevision=None):
        self._checkExpectedRevision(expectedRevision)
        directory = self.directory() if root is None else self.adapterDirectory(root)
        candidate = AgentConfigBuilder(self)
        candidate._adapter_home = directory
        with self._publicationLock(directory):
            if (directory / self.CONFIG_FILENAME).exists():
                current = self.loadFrom(directory)
                if expectedRevision is not None and current.revision != expectedRevision:
                    raise AgentConfigConflict("Configuration revision conflict")
                revision = current.revision + 1
            else:
                if expectedRevision is not None:
                    raise AgentConfigConflict("Configuration revision conflict")
                revision = 0
            candidate._checkCandidate(None)
            candidate._publishDocument(revision)
        return candidate
