"""Static configuration builders, serialization, and provider discovery."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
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
            return Path(cls.HOME)
        if not isinstance(value, (str, Path)):
            raise TypeError("EnvConfig home must be a path")
        if isinstance(value, str) and not value.strip():
            raise ValueError("EnvConfig home must not be empty")
        home = Path(value)
        cls.HOME = home
        cls.HOME_CONTEXTS = home / "contexts"
        cls.HOME_CACHE = home / "cache"
        return home

    def workspace(self, value=_UNSET):
        if value is _UNSET:
            return self._workspace
        if value is not None and not isinstance(value, (str, Path)):
            raise TypeError("EnvConfig workspace must be a path")
        if isinstance(value, str) and not value.strip():
            raise ValueError("EnvConfig workspace must not be empty")
        self._workspace = None if value is None else Path(value)
        return self.root

    def paths(self, value=_UNSET):
        if value is _UNSET:
            return self._paths
        if not isinstance(value, (tuple, list)):
            raise ValueError("EnvConfig paths must be a sequence")
        result = []
        for entry in value:
            if not isinstance(entry, (tuple, list)) or len(entry) != 2 or type(entry[1]) is not bool:
                raise ValueError("EnvConfig paths entries must be (Path, bool) pairs")
            path = entry[0]
            if not isinstance(path, (str, Path)) or isinstance(path, str) and not path.strip():
                raise ValueError("EnvConfig paths entry must be a path")
            result.append((Path(path), entry[1]))
        self._paths = tuple(result)
        return self.root

    def env_vals(self, value=_UNSET):
        if value is _UNSET:
            return dict(self._env_vals)
        value = {} if value is None else value
        if not isinstance(value, Mapping):
            raise ValueError("Environment must be a mapping")
        result = {}
        for key, item in value.items():
            if not isinstance(key, str) or not key or "=" in key or "\0" in key:
                raise ValueError("Environment names must be nonempty and contain no '=' or NUL")
            if not isinstance(item, str) or "\0" in item:
                raise ValueError("Environment values must be strings without NUL")
            result[key] = item
        self._env_vals = result
        return self.root

    def mode(self, value=_UNSET):
        if value is _UNSET:
            return self._mode
        if not isinstance(value, str) or value not in {"host", "sandbox"}:
            raise ValueError("EnvConfig mode must be host or sandbox")
        self._mode = value
        return self.root


class ProviderConfigBuilder:
    def __init__(self, root):
        self.root = root
        self._providers = {}
        self._model = None

    def providers(self, value=_UNSET):
        if value is _UNSET:
            return dict(self._providers)
        if isinstance(value, Mapping):
            entries = list(value.items())
        elif isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            if any(not isinstance(spec, ProviderSpec) for spec in value):
                raise ValueError("ProviderConfig providers must contain ProviderSpec values")
            entries = [(spec.name, spec) for spec in value]
        else:
            raise ValueError("ProviderConfig providers must be a mapping or sequence")
        providers = {}
        for name, spec in entries:
            ProviderConfig.validateName(name)
            if not isinstance(spec, ProviderSpec):
                raise ValueError("Provider must be a ProviderSpec")
            if spec.name != name:
                raise ValueError("Provider mapping key and spec name differ")
            if name in providers:
                raise ValueError("Duplicate provider name")
            providers[name] = spec
        self._providers = providers
        return self.root

    def model(self, value=_UNSET):
        if value is _UNSET:
            return self._model
        if value is not None and not isinstance(value, ModelSpec):
            raise ValueError("Agent model must be a ModelSpec or None")
        self._model = value
        return self.root

    @staticmethod
    def getProvidedModelList(spec, try_efforts=False):
        if not isinstance(spec, ProviderSpec):
            raise TypeError("Provider must be a ProviderSpec")
        if type(try_efforts) is not bool:
            raise TypeError("try_efforts must be a bool")
        probe_value = "__agentrig_probe__"
        supported_re = re.compile(
            r"(?:supported\s+values\s+are|must\s+be\s+one\s+of|expected\s+one\s+of)\s*:\s*([^.\n]+)",
            re.IGNORECASE,
        )
        token_re = re.compile(r"['\"`]([^'\"`\s]+)['\"`]")

        def parseSupportedEfforts(body):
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
            if probe_value not in message and "effort" not in param.lower():
                return ()
            match = supported_re.search(message)
            if match is None:
                return ()
            values = [token for token in token_re.findall(match.group(1))
                      if token and token != probe_value]
            return tuple(dict.fromkeys(values))

        def probeModelEfforts(model_name):
            gateway = spec.gateway.rstrip("/")
            if spec.api_format is ApiFormat.OPENAI:
                url = gateway + "/responses"
                payload = {"model": model_name, "input": "hi", "store": False,
                           "reasoning": {"effort": probe_value}}
            else:
                url = gateway + "/chat/completions"
                payload = {"model": model_name, "messages": [{"role": "user", "content": "hi"}],
                           "max_tokens": 1, "reasoning_effort": probe_value}
            request = Request(
                url, data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Accept": "application/json",
                    "User-Agent": "agentrig/0.1.0",
                    **spec.headers,
                    "Authorization": "Bearer " + spec.api_key,
                    "Content-Type": "application/json",
                }, method="POST",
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
                return parseSupportedEfforts(body)
            except (URLError, OSError, TimeoutError, ValueError):
                return ()

        request = Request(
            spec.gateway.rstrip("/") + "/models",
            headers={
                "Accept": "application/json",
                "User-Agent": "agentrig/0.1.0",
                **spec.headers,
                "Authorization": "Bearer " + spec.api_key,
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
            probed = list(executor.map(probeModelEfforts, model_names))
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
            name = self.resolveFactory(value).name
        else:
            name = HarnessConfig(value).name
        if name != self._name:
            self._options = {}
        self._name = name
        return self.root

    def options(self, value=_UNSET):
        def plain(item):
            if isinstance(item, Mapping):
                return {key: plain(entry) for key, entry in item.items()}
            if isinstance(item, (tuple, list)):
                return [plain(entry) for entry in item]
            return item

        if value is _UNSET:
            return plain(self._options)
        if value is None:
            raise ValueError("Harness options must be a JSON object")
        self._options = plain(HarnessConfig(self._name, value).options)
        return self.root

    def default(self, target=None):
        factory = self.resolveFactory(target)
        candidate = AgentConfigBuilder(self.root)
        env = (candidate.env.workspace(), candidate.env.paths(),
               candidate.env.env_vals(), candidate.env.mode())
        factory.default(candidate)
        if env != (candidate.env.workspace(), candidate.env.paths(),
                   candidate.env.env_vals(), candidate.env.mode()):
            raise ValueError("Harness default cannot modify environment")
        if candidate.harness.name() != factory.name:
            raise ValueError("Harness default must select its factory name")
        providers = candidate.provider.providers()
        model = candidate.provider.model()
        harness = HarnessConfig(candidate.harness.name(), candidate.harness.options())
        options = candidate.harness.options()
        self.root.provider.providers(providers)
        self.root.provider.model(model)
        self.root.harness.name(harness.name).harness.options(options)
        return self.root

    def resolveFactory(self, target=None):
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
    def __init__(self, source=None):
        self.env = EnvConfigBuilder(self)
        self.provider = ProviderConfigBuilder(self)
        self.harness = HarnessConfigBuilder(self)
        if isinstance(source, AgentConfig):
            source = source.builder
        if isinstance(source, AgentConfigBuilder):
            self.env.workspace(source.env.workspace()).env.paths(source.env.paths()).env.env_vals(source.env.env_vals()).env.mode(source.env.mode())
            self.harness.name(source.harness.name()).harness.options(source.harness.options())
            self.provider.providers(source.provider.providers())
            self.provider.model(source.provider.model())
        elif source is not None:
            raise TypeError("Source must be an AgentConfigBuilder or AgentConfig")

    def validate(self):
        HarnessConfig(self.harness.name(), self.harness.options())
        home = EnvConfigBuilder.home()
        contexts = Path(EnvConfigBuilder.HOME_CONTEXTS)
        cache = Path(EnvConfigBuilder.HOME_CACHE)
        if contexts != home / "contexts" or cache != home / "cache":
            raise ValueError("EnvConfig home directories must be children of home")
        self.harness.resolveFactory().validate(self)

    def build(self):
        self.validate()
        factory = self.harness.resolveFactory()
        requested = self.env.paths()
        home = EnvConfigBuilder.home()
        contexts = Path(EnvConfigBuilder.HOME_CONTEXTS)
        cache = Path(EnvConfigBuilder.HOME_CACHE)
        if self.env.mode() == "sandbox":
            from ..harness import RequiredPath
            declarations = factory.getRequiredPaths(self.env.env_vals(), cache)
            if not isinstance(declarations, (tuple, list)) or any(not isinstance(item, RequiredPath) for item in declarations):
                raise ValueError("HarnessFactory required paths must contain RequiredPath values")
            declarations = tuple(dict.fromkeys(declarations))
        else:
            declarations = ()
        required = tuple((item.path, item.writable) for item in declarations)
        ownership = {path: False for path, _ in requested}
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
            env = EnvConfig(self.env.workspace(), tuple(grants.items()), self.env.env_vals(), self.env.mode(),
                            owned_paths=owned, home=home,
                            home_contexts=contexts, home_cache=cache)
            model = self.provider.model()
            spec = self.provider.providers().get(model.provider) if model is not None else None
            return AgentConfig(
                harness=HarnessConfig(self.harness.name(), self.harness.options()),
                provider=ProviderConfig(spec, model), env=env, builder=self,
            )
        except BaseException:
            if env is not None:
                env.close()
            else:
                for path in reversed(owned):
                    shutil.rmtree(path)
            raise

    @staticmethod
    def parseJsonFile(path):
        if not isinstance(path, (str, Path)):
            raise TypeError("Configuration path must be a path")
        if isinstance(path, str) and not path.strip():
            raise ValueError("Configuration path must not be empty")
        target = Path(path)

        def objectPairs(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError(f"Duplicate configuration key: {key}")
                result[key] = value
            return result

        def invalidConstant(value):
            raise ValueError(f"Invalid JSON constant: {value}")

        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"Configuration path must be a regular file: {target}")
        try:
            return json.loads(target.read_bytes().decode("utf-8"),
                              object_pairs_hook=objectPairs, parse_constant=invalidConstant)
        except FileNotFoundError as error:
            raise FileNotFoundError(f"Agent configuration not found: {target}") from error
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise ValueError("Agent configuration is invalid") from error

    @staticmethod
    def writeJsonFile(path, value):
        if not isinstance(path, (str, Path)):
            raise TypeError("Configuration path must be a path")
        if isinstance(path, str) and not path.strip():
            raise ValueError("Configuration path must not be empty")
        target = Path(path)
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError(f"Configuration path must be a regular file: {target}")
        data = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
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

    @classmethod
    def readHomeConfig(cls):
        document = cls.parseJsonFile(EnvConfigBuilder.home() / "config.json")
        allowed = {"provider_config", "default_harness", "default_model", "default_options"}
        if not isinstance(document, dict) or "provider_config" not in document or set(document) - allowed:
            raise ValueError("Invalid configuration fields")
        if not isinstance(document["provider_config"], list):
            raise ValueError("provider_config must be an array")
        builder = cls()
        if "default_harness" in document:
            value = document["default_harness"]
            builder.harness.name("native" if value is None else value)
        builder.harness.default()
        saved_options = document.get("default_options")
        if saved_options is not None:
            if not isinstance(saved_options, dict):
                raise ValueError("Harness options must be a JSON object")
            options = builder.harness.options()
            options.update(saved_options)
            builder.harness.options(options)
        builder.provider.providers([ProviderSpec.fromJson(item) for item in document["provider_config"]])
        if "default_model" in document:
            value = document["default_model"]
            builder.provider.model(None if value is None else ModelSpec.fromJson(value))
        return builder

    def writeHomeConfig(self):
        home = EnvConfigBuilder.home()
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(home, 0o700)
        model = self.provider.model()
        self.writeJsonFile(home / "config.json", {
            "provider_config": [spec.toJson() for spec in self.provider.providers().values()],
            "default_harness": self.harness.name(),
            "default_model": None if model is None else model.toJson(),
            "default_options": self.harness.options(),
        })

    @classmethod
    def default(cls):
        return cls.readHomeConfig()

    @classmethod
    def getProviderList(cls):
        document = cls.parseJsonFile(EnvConfigBuilder.home() / "config.json")
        allowed = {"provider_config", "default_harness", "default_model", "default_options"}
        if not isinstance(document, dict) or "provider_config" not in document or set(document) - allowed:
            raise ValueError("Invalid configuration fields")
        if not isinstance(document["provider_config"], list):
            raise ValueError("provider_config must be an array")
        providers = [ProviderSpec.fromJson(item) for item in document["provider_config"]]
        if len({spec.name for spec in providers}) != len(providers):
            raise ValueError("Duplicate provider name")
        return providers

    @classmethod
    def load(cls, path):
        document = cls.parseJsonFile(path)
        if not isinstance(document, dict) or set(document) != {"env", "harness", "provider_config", "model"}:
            raise ValueError("Invalid configuration fields")
        env = document["env"]
        fields = {"workspace", "paths", "env_vals", "mode"}
        if not isinstance(env, Mapping) or set(env) != fields:
            raise ValueError("Configuration env requires workspace, paths, env_vals and mode")
        workspace_raw = env["workspace"]
        if workspace_raw is not None and not isinstance(workspace_raw, str):
            raise ValueError("Configuration env.workspace must be a string or null")
        if isinstance(workspace_raw, str) and not workspace_raw.strip():
            raise ValueError("Configuration env.workspace must not be empty")
        workspace = None if workspace_raw is None else Path(workspace_raw)
        if not isinstance(env["paths"], list):
            raise ValueError("Configuration env.paths must be an array")
        paths = []
        for entry in env["paths"]:
            if not isinstance(entry, list) or len(entry) != 2 or not isinstance(entry[0], str) or type(entry[1]) is not bool:
                raise ValueError("Configuration env.paths entries must be [path, writable] pairs")
            if not entry[0].strip():
                raise ValueError("Configuration env.paths entry must not be empty")
            paths.append((Path(entry[0]), entry[1]))
        if not isinstance(env["env_vals"], Mapping):
            raise ValueError("Configuration env.env_vals must be an object")
        harness_doc = document["harness"]
        if not isinstance(harness_doc, Mapping) or set(harness_doc) != {"name", "options"}:
            raise ValueError("Configuration harness requires name and options")
        harness = HarnessConfig(harness_doc["name"], harness_doc["options"])
        if not isinstance(document["provider_config"], list):
            raise ValueError("provider_config must be an array")
        providers = [ProviderSpec.fromJson(item) for item in document["provider_config"]]
        model_raw = document["model"]
        model = None if model_raw is None else ModelSpec.fromJson(model_raw)
        builder = cls()
        builder.env.workspace(workspace).env.paths(paths).env.env_vals(env["env_vals"]).env.mode(env["mode"])
        builder.harness.name(harness.name).harness.options(harness_doc["options"])
        builder.provider.providers(providers)
        builder.provider.model(model)
        return builder

    def save(self, path):
        if not isinstance(path, (str, Path)):
            raise TypeError("EnvConfig path must be a path")
        if isinstance(path, str) and not path.strip() or isinstance(path, Path) and not path.parts:
            raise ValueError("EnvConfig path must not be empty")
        target = Path(path)
        if target.is_symlink() or target.is_dir():
            raise ValueError(f"Configuration path must be a regular file: {target}")
        workspace = self.env.workspace()
        paths = self.env.paths()
        env_vals = self.env.env_vals()
        mode = self.env.mode()
        harness = HarnessConfig(self.harness.name(), self.harness.options())
        providers = self.provider.providers()
        model = self.provider.model()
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
            "provider_config": [spec.toJson() for spec in providers.values()],
            "model": None if model is None else model.toJson(),
        }
        self.writeJsonFile(target, document)
