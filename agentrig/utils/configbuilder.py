"""Static configuration builders, serialization, and provider discovery."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from fcntl import LOCK_EX, flock
from importlib import metadata
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
import sysconfig
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import (AgentConfig, ApiFormat, CliToolConfig, EnvConfig,
                     HarnessConfig, ModelSpec,
                     ProviderConfig, ProviderSpec)
from .misc import Json

if TYPE_CHECKING:
    from ..clits import CliTool

_UNSET = object()
_HARNESS_ABSTRACT_FIELDS = ("auto_compact", "auto_prune", "allow_commands", "allow_web", "allow_subagents")
_HOME_CONFIG_KEYS = {
    "provider_config", "default_harness", "default_model",
    "default_auto_compact", "default_auto_prune", "default_allow_commands",
    "default_allow_web", "default_allow_subagents",
}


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
            if not isinstance(path, (str, Path)):
                raise ValueError("EnvConfig paths entry must be a path")
            if isinstance(path, str) and not path.strip():
                raise ValueError("EnvConfig paths entry must not be empty")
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

    def validate(self) -> None:
        directories = self.HOME, self.HOME_CONTEXTS, self.HOME_CACHE
        if any(not isinstance(path, (str, Path)) or isinstance(path, str) and not path.strip()
               for path in directories):
            raise ValueError("EnvConfig HOME, HOME_CONTEXTS and HOME_CACHE must be paths")
        home, contexts, cache = map(Path, directories)
        if contexts != home / "contexts" or cache != home / "cache":
            raise ValueError("EnvConfig home directories must be children of home")

    def build(
        self,
        *,
        extra_paths: Sequence[tuple[Path, bool]] = (),
        owned_paths: Sequence[Path] = (),
        extra_env: Mapping[str, str] | None = None,
    ) -> EnvConfig:
        self.validate()
        workspace, paths, env_vals, mode = self.workspace(), self.paths(), self.env_vals(), self.mode()
        if extra_env is not None:
            if not isinstance(extra_env, Mapping):
                raise ValueError("Environment must be a mapping")
            for key, item in extra_env.items():
                if not isinstance(key, str) or not key or "=" in key or "\0" in key:
                    raise ValueError("Environment names must be nonempty and contain no '=' or NUL")
                if not isinstance(item, str) or "\0" in item:
                    raise ValueError("Environment values must be strings without NUL")
                env_vals[key] = item
        home, contexts, cache = map(Path, (self.HOME, self.HOME_CONTEXTS, self.HOME_CACHE))
        cache_root, socket_root = cache.absolute(), cache.absolute() / "clits"
        owned = ()
        if mode == "sandbox":
            if not isinstance(extra_paths, (tuple, list)) or any(
                not isinstance(entry, (tuple, list)) or len(entry) != 2
                or not isinstance(entry[0], Path) or type(entry[1]) is not bool
                for entry in extra_paths
            ):
                raise ValueError("Sandbox extra paths must contain (Path, bool) pairs")
            if not isinstance(owned_paths, (tuple, list)) or any(not isinstance(path, Path) for path in owned_paths):
                raise ValueError("Sandbox owned paths must contain Path values")
            owned = tuple(dict.fromkeys(owned_paths))
            for directory in owned:
                if (not directory.is_absolute() or ".." in directory.parts or directory == cache_root
                        or not directory.is_relative_to(cache_root)
                        or directory == socket_root or directory.is_relative_to(socket_root)
                        or any(parent in owned for parent in directory.parents)
                        or any(p.is_symlink() or (p.exists() and not p.is_dir()) for p in directory.parents)
                        or directory.exists() or directory.is_symlink()):
                    raise ValueError(f"Owned cache path must be a new exclusive child of HOME_CACHE: {directory}")
            permissions, grants = {}, {}
            resolved_cache, resolved_sockets = cache_root.resolve(), socket_root.resolve()
            mounts = ((workspace, True), *paths) if workspace is not None else tuple(paths)
            for index, (path, writable) in enumerate(mounts):
                actual = path.resolve()
                if resolved_cache.is_relative_to(actual):
                    raise ValueError(f"Sandbox paths must not grant the entire HOME_CACHE: {path}")
                if (any(directory.is_relative_to(actual) or actual.is_relative_to(directory) for directory in owned)
                        or resolved_sockets.is_relative_to(actual) or actual.is_relative_to(resolved_sockets)):
                    raise ValueError(f"Conflicting path ownership: {path}")
                if permissions.setdefault(actual, writable) != writable:
                    raise ValueError(f"Conflicting path permissions: {path}")
                if workspace is None or index != 0:
                    grants[path] = writable
            for path, writable in extra_paths:
                actual = path.resolve()
                if resolved_cache.is_relative_to(actual):
                    raise ValueError(f"Sandbox paths must not grant the entire HOME_CACHE: {path}")
                if resolved_sockets.is_relative_to(actual):
                    raise ValueError(f"Sandbox extra paths must not grant HOME_CACHE/clits: {path}")
                if any(directory.is_relative_to(actual) or actual.is_relative_to(directory) for directory in owned):
                    raise ValueError(f"Conflicting path ownership: {path}")
                if permissions.setdefault(actual, writable) != writable:
                    raise ValueError(f"Conflicting path permissions: {path}")
                if not (path.is_file() or path.is_dir()):
                    raise ValueError(f"Sandbox extra path must be an existing file or directory: {path}")
                grants[path] = writable
            grants.update(dict.fromkeys(owned, True))
            paths = tuple(grants.items())
        created = []
        try:
            for directory in owned:
                missing = []
                parent = directory.parent
                while not parent.exists():
                    missing.append(parent)
                    parent = parent.parent
                created.extend(reversed(missing))
                directory.mkdir(parents=True, mode=0o700, exist_ok=False)
                created.append(directory)
                if directory.is_symlink() or not directory.is_dir() or directory.resolve() != directory:
                    raise ValueError(f"Owned cache path changed during allocation: {directory}")
            return EnvConfig(workspace, paths, env_vals, mode, owned_paths=owned, home=home,
                             home_contexts=contexts, home_cache=cache)
        except BaseException as failure:
            errors = []
            for directory in reversed(created):
                try:
                    if directory.exists() or directory.is_symlink():
                        shutil.rmtree(directory)
                except OSError as error:
                    errors.append(error)
            if errors:
                raise ExceptionGroup("Could not roll back owned paths", errors) from failure
            raise


class ProviderConfigBuilder:
    def __init__(self, root):
        self.root = root
        self._provider = None
        self._model = None

    def provider(self, value=_UNSET):
        if value is _UNSET:
            return self._provider
        if value is not None and not isinstance(value, ProviderSpec):
            raise ValueError("provider must be a ProviderSpec or None")
        self._provider = value
        return self.root

    def model(self, value=_UNSET):
        if value is _UNSET:
            return self._model
        if value is not None and not isinstance(value, ModelSpec):
            raise ValueError("Agent model must be a ModelSpec or None")
        self._model = value
        return self.root

    @staticmethod
    def getProvidedModelList(spec, fetch_details=False):
        if not isinstance(spec, ProviderSpec):
            raise TypeError("Provider must be a ProviderSpec")
        if type(fetch_details) is not bool:
            raise TypeError("fetch_details must be a bool")
        probe_value = "__agentrig_probe__"
        supported_re = re.compile(
            r"(?:supported\s+values\s+are|must\s+be\s+one\s+of|expected\s+one\s+of)\s*:\s*([^.\n]+)",
            re.IGNORECASE,
        )
        token_re = re.compile(r"['\"`]([^'\"`\s]+)['\"`]")

        def positiveInt(value):
            return value if type(value) is int and value > 0 else None

        def firstPositive(*values):
            for value in values:
                parsed = positiveInt(value)
                if parsed is not None:
                    return parsed
            return None

        def parseSupportedEfforts(body):
            if not isinstance(body, str) or not body:
                return ()
            message, param = body, ""
            try:
                error = Json.loads(body).get("error")
            except (ValueError, AttributeError):
                error = None
            if isinstance(error, dict):
                message = error["message"] if isinstance(error.get("message"), str) else message
                param = error["param"] if isinstance(error.get("param"), str) else param
            if probe_value not in message and "effort" not in param.lower():
                return ()
            match = supported_re.search(message)
            if match is None:
                return ()
            return tuple(dict.fromkeys(
                token for token in token_re.findall(match.group(1)) if token and token != probe_value
            ))

        try:
            package_version = metadata.distribution("agentrig").metadata.get("Version") or "dev"
        except metadata.PackageNotFoundError:
            package_version = "dev"
        user_agent = f"agentrig/{package_version}"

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
                    "User-Agent": user_agent,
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

        def fetchModelsDev():
            request = Request(
                "https://models.dev/api.json",
                headers={"Accept": "application/json", "User-Agent": user_agent},
            )
            try:
                with urlopen(request, timeout=10) as response:
                    catalog = Json.loads(response.read().decode("utf-8"))
            except (HTTPError, URLError, OSError, TimeoutError, ValueError):
                return {}
            if not isinstance(catalog, dict):
                return {}
            exact = {}
            suffix = {}
            for provider_entry in catalog.values():
                if not isinstance(provider_entry, dict):
                    continue
                entries = provider_entry.get("models")
                if not isinstance(entries, dict):
                    continue
                for model_id, entry in entries.items():
                    if not isinstance(entry, dict):
                        continue
                    limit = entry.get("limit") if isinstance(entry.get("limit"), dict) else {}
                    ctx = positiveInt(limit.get("context"))
                    max_out = positiveInt(limit.get("output"))
                    raw_variants = entry.get("variants")
                    variants = (
                        tuple(dict.fromkeys(k for k in raw_variants if isinstance(k, str) and k.strip()))
                        if isinstance(raw_variants, dict) else ()
                    )
                    if ctx is None and max_out is None and not variants:
                        continue
                    keys = []
                    if isinstance(model_id, str) and model_id:
                        keys.append(model_id)
                    entry_id = entry.get("id")
                    if isinstance(entry_id, str) and entry_id and entry_id not in keys:
                        keys.append(entry_id)
                    info = (ctx, max_out, variants)
                    for key in keys:
                        prev = exact.get(key)
                        if prev is None:
                            exact[key] = info
                        else:
                            exact[key] = (
                                prev[0] if prev[0] is not None else info[0],
                                prev[1] if prev[1] is not None else info[1],
                                prev[2] if prev[2] else info[2],
                            )
                        if "/" in key:
                            _, tail = key.split("/", 1)
                            if tail:
                                prev_s = suffix.get(tail)
                                if prev_s is None:
                                    suffix[tail] = info
                                else:
                                    suffix[tail] = (
                                        prev_s[0] if prev_s[0] is not None else info[0],
                                        prev_s[1] if prev_s[1] is not None else info[1],
                                        prev_s[2] if prev_s[2] else info[2],
                                    )
            return {"exact": exact, "suffix": suffix}

        def lookupModelsDev(index, name):
            exact = index.get("exact") or {}
            suffix = index.get("suffix") or {}
            if name in exact:
                return exact[name]
            stripped = name.split("/", 1)[1] if "/" in name else None
            if stripped and stripped in exact:
                return exact[stripped]
            if name in suffix:
                return suffix[name]
            if stripped and stripped in suffix:
                return suffix[stripped]
            return None

        request = Request(
            spec.gateway.rstrip("/") + "/models",
            headers={
                "Accept": "application/json",
                "User-Agent": user_agent,
                **spec.headers,
                "Authorization": "Bearer " + spec.api_key,
            },
        )
        try:
            with urlopen(request, timeout=30) as response:
                document = Json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            raise RuntimeError(f"Provider model discovery failed (HTTP {error.code})") from None
        except (URLError, OSError, TimeoutError) as error:
            raise RuntimeError("Provider model discovery failed: network error") from None
        except ValueError as error:
            raise ValueError("Provider model discovery returned invalid JSON") from None
        if not isinstance(document, dict) or not isinstance(document.get("data"), list):
            raise ValueError("Provider model discovery returned an invalid model list")
        model_names = []
        gateway_ctx = {}
        gateway_max = {}
        for item in document["data"]:
            if not isinstance(item, dict) or not isinstance(item.get("id"), str) or not item["id"].strip():
                raise ValueError("Provider model discovery returned an invalid model")
            if item["id"] in model_names:
                raise ValueError("Provider model discovery returned duplicate model names")
            name = item["id"]
            model_names.append(name)
            limit = item.get("limit") if isinstance(item.get("limit"), dict) else {}
            top_provider = item.get("top_provider") if isinstance(item.get("top_provider"), dict) else {}
            gateway_ctx[name] = firstPositive(
                item.get("context_window"),
                item.get("context_length"),
                item.get("max_model_len"),
                item.get("max_context_length"),
                item.get("max_input_tokens"),
                limit.get("context"),
            )
            gateway_max[name] = firstPositive(
                item.get("max_output_tokens"),
                item.get("max_completion_tokens"),
                item.get("max_tokens"),
                limit.get("output"),
                top_provider.get("max_completion_tokens"),
            )
        if not fetch_details or not model_names:
            return tuple(
                ModelSpec(spec.name, spec.api_format, name, (), None, gateway_ctx[name], gateway_max[name])
                for name in model_names
            )
        with ThreadPoolExecutor(max_workers=min(8, len(model_names))) as executor:
            probed = list(executor.map(probeModelEfforts, model_names))
        efforts_by_name = dict(zip(model_names, probed))

        def needsDetails():
            return any(
                gateway_ctx[n] is None or gateway_max[n] is None or not efforts_by_name[n]
                for n in model_names
            )

        if needsDetails():
            catalog_index = fetchModelsDev()
            for name in model_names:
                info = lookupModelsDev(catalog_index, name)
                if info is None:
                    continue
                if gateway_ctx[name] is None and info[0] is not None:
                    gateway_ctx[name] = info[0]
                if gateway_max[name] is None and info[1] is not None:
                    gateway_max[name] = info[1]
                if not efforts_by_name[name] and info[2]:
                    efforts_by_name[name] = info[2]

        if needsDetails():
            from .. import harness
            from ..harness import HarnessFactory

            local_by_name = {}
            for export in harness.__all__:
                candidate = getattr(harness, export, None)
                if (isinstance(candidate, type) and candidate is not HarnessFactory
                        and issubclass(candidate, HarnessFactory) and not inspect.isabstract(candidate)):
                    try:
                        catalog = candidate.getProvidedModelList()
                    except Exception:
                        continue
                    for item in catalog:
                        if not isinstance(item, ModelSpec):
                            continue
                        prev = local_by_name.get(item.name)
                        if prev is None:
                            local_by_name[item.name] = item
                        else:
                            local_by_name[item.name] = ModelSpec(
                                prev.provider, prev.api_format, prev.name,
                                prev.efforts or item.efforts, prev.effort,
                                prev.context_window if prev.context_window is not None else item.context_window,
                                prev.max_tokens if prev.max_tokens is not None else item.max_tokens,
                            )
            for name in model_names:
                item = local_by_name.get(name)
                if item is None:
                    continue
                if gateway_ctx[name] is None and item.context_window is not None:
                    gateway_ctx[name] = item.context_window
                if gateway_max[name] is None and item.max_tokens is not None:
                    gateway_max[name] = item.max_tokens
                if not efforts_by_name[name] and item.efforts:
                    efforts_by_name[name] = item.efforts

        return tuple(
            ModelSpec(spec.name, spec.api_format, name, efforts_by_name[name], None, gateway_ctx[name], gateway_max[name])
            for name in model_names
        )

    def build(self) -> ProviderConfig:
        self.validate()
        return ProviderConfig(self._provider, self._model)

    def validate(spec, model=None) -> bool | None:
        """Validate a bound selection locally or probe an explicitly supplied ProviderSpec."""
        if isinstance(spec, ProviderConfigBuilder):
            if model is not None:
                raise TypeError("Local provider validation takes no model argument")
            provider, model = spec.provider(), spec.model()
            if provider is not None:
                if model is None:
                    raise ValueError("ProviderConfig model is required when provider is set")
                if provider.name != model.provider:
                    raise ValueError("Provider and model provider differ")
                if provider.api_format != model.api_format:
                    raise ValueError("Provider and model api_format differ")
            return None
        if not isinstance(spec, ProviderSpec):
            raise TypeError("Provider must be a ProviderSpec")
        if model is not None and not isinstance(model, ModelSpec):
            raise ValueError("model must be a ModelSpec or None")
        models = ProviderConfigBuilder.getProvidedModelList(spec)
        return model is None or any(
            candidate.provider == model.provider and candidate.api_format == model.api_format
            and candidate.name == model.name for candidate in models
        )


class HarnessConfigBuilder:
    def __init__(self, root, source=None):
        self.root = root
        self._name = "native" if source is None else source.name()
        self._options = {} if source is None else source.options()
        self._auto_compact = None if source is None else source.auto_compact()
        self._auto_prune = None if source is None else source.auto_prune()
        self._allow_commands = None if source is None else source.allow_commands()
        self._allow_web = None if source is None else source.allow_web()
        self._allow_subagents = None if source is None else source.allow_subagents()

    def validate(self) -> None:
        self.resolveFactory()
        Json.validate(self._options)
        for field_name, value in (
            ("auto_compact", self._auto_compact),
            ("auto_prune", self._auto_prune),
            ("allow_commands", self._allow_commands),
            ("allow_web", self._allow_web),
            ("allow_subagents", self._allow_subagents),
        ):
            if value is not None and type(value) is not bool:
                raise ValueError(f"Harness {field_name} must be a boolean or None")

    def build(self) -> HarnessConfig:
        self.validate()
        return HarnessConfig(
            self._name, self._options,
            auto_compact=self._auto_compact,
            auto_prune=self._auto_prune,
            allow_commands=self._allow_commands,
            allow_web=self._allow_web,
            allow_subagents=self._allow_subagents,
        )

    def name(self, value=_UNSET, *, default=False):
        if value is _UNSET:
            return self._name
        if value is None:
            raise ValueError("Harness name cannot be None")
        if type(default) is not bool:
            raise TypeError("default must be a boolean")
        factory = self.resolveFactory(value)
        if factory.name != self._name:
            self._name = factory.name
            self._options = {}
        factory.setCfgBuilderOptions(self.root, default=default)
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
        self._options.update(plain(HarnessConfig(self._name, value).options))
        return self.root

    def auto_compact(self, value=_UNSET):
        if value is _UNSET:
            return self._auto_compact
        if value is not None and type(value) is not bool:
            raise ValueError("Harness auto_compact must be a boolean or None")
        self._auto_compact = value
        return self.root

    def auto_prune(self, value=_UNSET):
        if value is _UNSET:
            return self._auto_prune
        if value is not None and type(value) is not bool:
            raise ValueError("Harness auto_prune must be a boolean or None")
        self._auto_prune = value
        return self.root

    def allow_commands(self, value=_UNSET):
        if value is _UNSET:
            return self._allow_commands
        if value is not None and type(value) is not bool:
            raise ValueError("Harness allow_commands must be a boolean or None")
        self._allow_commands = value
        return self.root

    def allow_web(self, value=_UNSET):
        if value is _UNSET:
            return self._allow_web
        if value is not None and type(value) is not bool:
            raise ValueError("Harness allow_web must be a boolean or None")
        self._allow_web = value
        return self.root

    def allow_subagents(self, value=_UNSET):
        if value is _UNSET:
            return self._allow_subagents
        if value is not None and type(value) is not bool:
            raise ValueError("Harness allow_subagents must be a boolean or None")
        self._allow_subagents = value
        return self.root

    def default(self, target=None):
        return self.name(self._name if target is None else target, default=True)

    def resolveFactory(self, target=None):
        from .. import harness
        from ..harness import HarnessFactory
        target = self._name if target is None else target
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


class CliToolConfigBuilder:
    def __init__(self, root: AgentConfigBuilder, source: CliToolConfigBuilder | None = None):
        self.root = root
        self._tools = {} if source is None else source.tools()

    def add(self, tool_type: type[CliTool], *args, **kwargs) -> AgentConfigBuilder:
        from ..clits import CliTool

        if "cfg" in kwargs:
            raise TypeError("cfg is reserved by the framework and supplied by Agent")
        if not isinstance(tool_type, type) or CliTool not in tool_type.__mro__ or inspect.isabstract(tool_type):
            raise TypeError("Tool must be a concrete CliTool subclass")
        name = tool_type.name
        if name in self._tools:
            raise ValueError(f"Duplicate CLI tool name: {name!r}")
        tool_type.hookOutConfigure(self.root, *args, **kwargs)
        self._tools[name] = (tool_type, args, kwargs)
        return self.root

    def remove(self, name: str) -> AgentConfigBuilder:
        del self._tools[name]
        return self.root

    def clear(self) -> AgentConfigBuilder:
        self._tools.clear()
        return self.root

    def tools(self) -> dict[str, tuple[type[CliTool], tuple, dict]]:
        return {
            name: (tool_type, args, kwargs.copy())
            for name, (tool_type, args, kwargs) in self._tools.items()
        }

    def validate(self) -> None:
        for tool_type, args, kwargs in self._tools.values():
            tool_type.hookOutValidate(self.root, *args, **kwargs)

    def build(
        self,
        *,
        mode: str = "host",
        env_vals: Mapping[str, str] | None = None,
        home_cache: Path | None = None,
    ) -> CliToolConfig:
        if not isinstance(mode, str) or mode not in {"host", "sandbox"}:
            raise ValueError("EnvConfig mode must be host or sandbox")
        if env_vals is not None and not isinstance(env_vals, Mapping):
            raise ValueError("Environment must be a mapping")
        cache = EnvConfigBuilder.HOME_CACHE if home_cache is None else Path(home_cache)
        self.validate()
        declarations = self.tools()
        if not declarations:
            return CliToolConfig()
        socket_dir = cache.absolute() / "clits" / secrets.token_hex(4)
        limit = 107 if sys.platform.startswith("linux") else 103
        for name in declarations:
            address = socket_dir / f"{name}.sock"
            if len(os.fsencode(address)) > limit:
                raise ValueError(f"CLI tool socket path is too long ({limit} bytes maximum): {address}")
        clients = Path(__file__).resolve().parents[1] / "clits"
        env = dict(os.environ)
        if env_vals:
            env.update(env_vals)
        search_path = env.get("PATH", "")
        env_vals_out = {
            "PATH": os.pathsep.join((str(clients), search_path)) if search_path else str(clients),
            "AGENTRIG_TOOL": str(clients / "AGENTRIG_TOOL"),
            "AGENTRIG_TOOL_SOCKET_DIR": str(socket_dir),
            "AGENTRIG_TOOL_PYTHON": sys.executable,
            "AGENTRIG_TOOL_CLIENT": str(clients / "client.py"),
        }
        paths = []
        if mode == "sandbox":
            python = Path(sys.executable)
            runtime = [clients, Path("/bin/sh"), python, *(
                Path(v) for v in (sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib"),
                                  sysconfig.get_config_var("LIBDIR"), sysconfig.get_config_var("LIBPL"))
                if isinstance(v, str) and v and Path(v).is_dir()
            )]
            paths.extend((p, False) for entry in runtime for p in (entry, entry.resolve()))
            paths.append((socket_dir, True))
        socket_dir.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        socket_dir.mkdir(mode=0o700, exist_ok=False)
        return CliToolConfig(declarations, socket_dir, env_vals_out, tuple(dict.fromkeys(paths)))


class AgentConfigBuilder:
    def __init__(self, source=None):
        if isinstance(source, AgentConfig):
            source = source.builder
        if source is not None and not isinstance(source, AgentConfigBuilder):
            raise TypeError("Source must be an AgentConfigBuilder or AgentConfig")
        self.env = EnvConfigBuilder(self)
        self.provider = ProviderConfigBuilder(self)
        self.harness = HarnessConfigBuilder(self, source.harness if source is not None else None)
        if source is not None:
            self.env.workspace(source.env.workspace()).env.paths(source.env.paths()).env.env_vals(source.env.env_vals()).env.mode(source.env.mode())
            self.provider.provider(source.provider.provider())
            self.provider.model(source.provider.model())
        self.clits = CliToolConfigBuilder(self, source.clits if source is not None else None)

    def validate(self) -> None:
        self.harness.validate()
        self.provider.validate()
        self.env.validate()
        self.clits.validate()
        self.harness.resolveFactory().canCfgBuilderWorks(self)

    def build(self) -> AgentConfig:
        factory = self.harness.resolveFactory()
        harness = self.harness.build()
        provider = self.provider.build()
        mode = self.env.mode()
        env_vals = self.env.env_vals()
        home_cache = Path(EnvConfigBuilder.HOME_CACHE)
        clits = self.clits.build(mode=mode, env_vals=env_vals, home_cache=home_cache)
        env = None
        try:
            extra_paths = ()
            owned_paths = ()
            if mode == "sandbox":
                effective_env = {**os.environ, **env_vals}
                required = factory.getRequiredPaths(effective_env.copy(), home_cache)
                owned_paths = factory.getOwnedPaths(effective_env.copy(), home_cache)
                if not isinstance(required, (tuple, list)) or any(
                    not isinstance(entry, (tuple, list)) or len(entry) != 2
                    or not isinstance(entry[0], Path) or type(entry[1]) is not bool
                    for entry in required
                ):
                    raise ValueError("HarnessFactory required paths must contain (Path, bool) pairs")
                if not isinstance(owned_paths, (tuple, list)) or any(not isinstance(path, Path) for path in owned_paths):
                    raise ValueError("HarnessFactory owned paths must contain Path values")
                extra_paths = (*required, *clits.paths)
            env = self.env.build(
                extra_paths=extra_paths,
                owned_paths=owned_paths,
                extra_env=clits.env_vals if clits.tools else None,
            )
            factory.canCfgBuilderWorks(self)
            return AgentConfig(harness=harness, provider=provider, env=env, builder=self, clits=clits)
        except BaseException:
            if env is not None:
                env.close()
            clits.close()
            raise

    @classmethod
    def readHomeConfig(cls):
        document = Json.readFile(EnvConfigBuilder.home() / "config.json")
        if not isinstance(document, dict) or set(document) - _HOME_CONFIG_KEYS:
            raise ValueError("Invalid configuration fields")
        entries = document.get("provider_config")
        if not isinstance(entries, list):
            raise ValueError("provider_config must be an array")
        providers = {}
        for entry in entries:
            spec = ProviderSpec.fromJson(entry)
            if spec.name in providers:
                raise ValueError("Duplicate provider name")
            providers[spec.name] = spec
        builder = cls()
        builder.harness.default(document.get("default_harness"))
        if "default_auto_compact" in document:
            builder.harness.auto_compact(document["default_auto_compact"])
        if "default_auto_prune" in document:
            builder.harness.auto_prune(document["default_auto_prune"])
        if "default_allow_commands" in document:
            builder.harness.allow_commands(document["default_allow_commands"])
        if "default_allow_web" in document:
            builder.harness.allow_web(document["default_allow_web"])
        if "default_allow_subagents" in document:
            builder.harness.allow_subagents(document["default_allow_subagents"])
        if "default_model" in document:
            value = document["default_model"]
            builder.provider.model(None if value is None else ModelSpec.fromJson(value))
        model = builder.provider.model()
        builder.provider.provider(providers.get(model.provider) if model is not None else None)
        return builder

    def writeHomeConfig(self, *, providers: Sequence[ProviderSpec] | None = None) -> None:
        home = EnvConfigBuilder.home()
        spec, model = self.provider.provider(), self.provider.model()
        ProviderConfig(spec, model)
        explicit = None
        if providers is not None:
            if not isinstance(providers, Sequence) or isinstance(providers, (str, bytes, bytearray)):
                raise ValueError("provider_config must be a sequence of ProviderSpec values")
            explicit = {}
            for entry in providers:
                if not isinstance(entry, ProviderSpec):
                    raise ValueError("provider_config must contain ProviderSpec values")
                if entry.name in explicit:
                    raise ValueError("Duplicate provider name")
                explicit[entry.name] = entry
            if spec is not None and explicit.get(spec.name) != spec:
                raise ValueError("Selected provider does not match provider_config")
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            flock(fd, LOCK_EX)
            if explicit is not None:
                library = dict(explicit)
            else:
                try:
                    library = {entry.name: entry for entry in self.getProviderList()}
                except FileNotFoundError:
                    library = {}
                if spec is not None:
                    library[spec.name] = spec
            if spec is None and model is not None and model.provider in library:
                raise ValueError("Native model provider conflicts with provider_config")
            document = {
                "provider_config": [entry.toJson() for entry in library.values()],
                "default_harness": self.harness.name(),
                "default_model": None if model is None else model.toJson(),
            }
            for field_name, value in (
                ("auto_compact", self.harness.auto_compact()),
                ("auto_prune", self.harness.auto_prune()),
                ("allow_commands", self.harness.allow_commands()),
                ("allow_web", self.harness.allow_web()),
                ("allow_subagents", self.harness.allow_subagents()),
            ):
                if value is not None:
                    document[f"default_{field_name}"] = value
            Json.validate(document)
            os.fchmod(fd, 0o700)
            Json.writeFile(home / "config.json", document)
        finally:
            os.close(fd)

    @classmethod
    def default(cls):
        return cls.readHomeConfig()

    @classmethod
    def getProviderList(cls):
        document = Json.readFile(EnvConfigBuilder.home() / "config.json")
        if not isinstance(document, dict) or set(document) - _HOME_CONFIG_KEYS:
            raise ValueError("Invalid configuration fields")
        entries = document.get("provider_config")
        if not isinstance(entries, list):
            raise ValueError("provider_config must be an array")
        providers = {}
        for entry in entries:
            spec = ProviderSpec.fromJson(entry)
            if spec.name in providers:
                raise ValueError("Duplicate provider name")
            providers[spec.name] = spec
        return list(providers.values())

    @classmethod
    def load(cls, path):
        document = Json.readFile(path)
        if not isinstance(document, dict) or set(document) != {"env", "harness", "provider_config", "model"}:
            raise ValueError("Invalid configuration fields")
        env = document["env"]
        if not isinstance(env, Mapping) or set(env) != {"workspace", "paths", "env_vals", "mode"}:
            raise ValueError("Configuration env requires workspace, paths, env_vals and mode")
        if env["workspace"] is not None and not isinstance(env["workspace"], str):
            raise ValueError("Configuration env.workspace must be a string or null")
        if not isinstance(env["paths"], list) or any(
            not isinstance(e, list) or len(e) != 2 or not isinstance(e[0], str) or type(e[1]) is not bool
            for e in env["paths"]
        ):
            raise ValueError("Configuration env.paths entries must be [path, writable] pairs")
        harness_doc = document["harness"]
        allowed_harness_keys = {"name", "options", *_HARNESS_ABSTRACT_FIELDS}
        if (not isinstance(harness_doc, Mapping)
                or not {"name", "options"} <= set(harness_doc)
                or set(harness_doc) - allowed_harness_keys):
            raise ValueError("Configuration harness requires name and options and optional abstract flags")
        harness = HarnessConfig(
            harness_doc["name"], harness_doc["options"],
            **{field_name: harness_doc.get(field_name) for field_name in _HARNESS_ABSTRACT_FIELDS},
        )
        provider_raw = document["provider_config"]
        if isinstance(provider_raw, list):
            if len(provider_raw) > 1:
                raise ValueError("Legacy provider_config contains multiple entries; select one provider first")
            provider_raw = provider_raw[0] if provider_raw else None
        spec = None if provider_raw is None else ProviderSpec.fromJson(provider_raw)
        model = None if document["model"] is None else ModelSpec.fromJson(document["model"])
        return (cls()
                .env.workspace(env["workspace"]).env.paths(env["paths"])
                .env.env_vals(env["env_vals"]).env.mode(env["mode"])
                .harness.name(harness.name).harness.options(harness_doc["options"])
                .harness.auto_compact(harness.auto_compact)
                .harness.auto_prune(harness.auto_prune)
                .harness.allow_commands(harness.allow_commands)
                .harness.allow_web(harness.allow_web)
                .harness.allow_subagents(harness.allow_subagents)
                .provider.provider(spec).provider.model(model))

    def save(self, path):
        workspace, model, provider = self.env.workspace(), self.provider.model(), self.provider.provider()
        harness = HarnessConfig(
            self.harness.name(), self.harness.options(),
            auto_compact=self.harness.auto_compact(),
            auto_prune=self.harness.auto_prune(),
            allow_commands=self.harness.allow_commands(),
            allow_web=self.harness.allow_web(),
            allow_subagents=self.harness.allow_subagents(),
        )
        harness_doc = {"name": harness.name, "options": self.harness.options()}
        for field_name, value in (
            ("auto_compact", harness.auto_compact),
            ("auto_prune", harness.auto_prune),
            ("allow_commands", harness.allow_commands),
            ("allow_web", harness.allow_web),
            ("allow_subagents", harness.allow_subagents),
        ):
            if value is not None:
                harness_doc[field_name] = value
        Json.writeFile(path, {
            "env": {
                "workspace": None if workspace is None else str(workspace),
                "paths": [[str(p), writable] for p, writable in self.env.paths()],
                "env_vals": self.env.env_vals(),
                "mode": self.env.mode(),
            },
            "harness": harness_doc,
            "provider_config": None if provider is None else provider.toJson(),
            "model": None if model is None else model.toJson(),
        })
