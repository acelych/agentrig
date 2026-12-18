"""Static configuration builders, serialization, and provider discovery."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
import errno
from fcntl import LOCK_EX, flock
import inspect
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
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
_HOME_CONFIG_KEYS = {"provider_config", "default_harness", "default_model", "default_options"}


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


    def validate(self) -> None:
        directories = self.HOME, self.HOME_CONTEXTS, self.HOME_CACHE
        if any(not isinstance(path, (str, Path)) or isinstance(path, str) and not path.strip()
               for path in directories):
            raise ValueError("EnvConfig HOME, HOME_CONTEXTS and HOME_CACHE must be paths")
        home, contexts, cache = map(Path, directories)
        if contexts != home / "contexts" or cache != home / "cache":
            raise ValueError("EnvConfig home directories must be children of home")

    def build(self, *, paths=None, env_vals=None) -> EnvConfig:
        self.validate()
        workspace = self.workspace()
        paths = self.paths() if paths is None else paths
        env_vals = self.env_vals() if env_vals is None else env_vals
        mode = self.mode()
        home, contexts, cache = map(Path, (self.HOME, self.HOME_CONTEXTS, self.HOME_CACHE))
        cache_root = cache.absolute()
        socket_root = cache_root / "clits"
        owned = ()
        if mode == "sandbox":
            factory = self.root.harness.resolveFactory()
            required = factory.getRequiredPaths(env_vals.copy(), cache)
            owned = factory.getOwnedPaths(env_vals.copy(), cache)
            if not isinstance(required, (tuple, list)) or any(
                not isinstance(entry, (tuple, list)) or len(entry) != 2
                or not isinstance(entry[0], Path) or type(entry[1]) is not bool for entry in required
            ):
                raise ValueError("HarnessFactory required paths must contain (Path, bool) pairs")
            if not isinstance(owned, (tuple, list)) or any(not isinstance(path, Path) for path in owned):
                raise ValueError("HarnessFactory owned paths must contain Path values")
            owned = tuple(dict.fromkeys(owned))
            if any(path == cache.absolute() / "clits" or path.is_relative_to(cache.absolute() / "clits") for path in owned):
                raise ValueError("Product owned paths must not use the CLI socket root")

        directories = owned
        for directory in directories:
            if (not directory.is_absolute() or ".." in directory.parts or directory == cache_root
                    or not directory.is_relative_to(cache_root)
                    or any(parent in directories for parent in directory.parents)):
                raise ValueError(f"Owned cache path must be an exclusive absolute child of HOME_CACHE: {directory}")
            if any(parent.is_symlink() or (parent.exists() and not parent.is_dir()) for parent in directory.parents):
                raise ValueError(f"Owned cache path has an unsafe ancestor: {directory}")
            try:
                directory.lstat()
            except FileNotFoundError:
                pass
            else:
                raise ValueError(f"Owned cache path requires a new directory: {directory}")

        if mode == "sandbox":
            permissions = {}
            grants = {}
            resolved_cache, resolved_sockets = cache_root.resolve(), socket_root.resolve()
            planned_socket = Path(env_vals["AGENTRIG_TOOL_SOCKET_DIR"]).resolve() \
                if "AGENTRIG_TOOL_SOCKET_DIR" in env_vals else None
            mounts = paths + tuple(required)
            if workspace is not None:
                mounts = ((workspace, True), *mounts)
            for index, (path, writable) in enumerate(mounts):
                actual = path.resolve()
                if resolved_cache.is_relative_to(actual):
                    raise ValueError(f"Sandbox paths must not grant the entire HOME_CACHE: {path}")
                socket_conflict = actual.is_relative_to(resolved_sockets) and actual != planned_socket
                if (any(directory.is_relative_to(actual) or actual.is_relative_to(directory) for directory in owned)
                        or resolved_sockets.is_relative_to(actual) or socket_conflict):
                    raise ValueError(f"Conflicting path ownership: {path}")
                if permissions.setdefault(actual, writable) != writable:
                    raise ValueError(f"Conflicting path permissions: {path}")
                if workspace is None or index != 0:
                    grants[path] = writable
            for path, _ in required:
                if not (path.is_file() or path.is_dir()):
                    raise ValueError(f"HarnessFactory required path must be an existing file or directory: {path}")
            grants.update(dict.fromkeys(directories, True))
            paths = tuple(grants.items())

        # Open each parent without following symlinks. The directory descriptors
        # also anchor rollback if a parent is renamed during allocation.
        with ExitStack() as descriptors:
            created_parents = []
            created_leaves = []
            opened = {}
            flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
            try:
                for directory in directories:
                    for parent in reversed(directory.parents):
                        if parent in opened:
                            continue
                        if parent == parent.parent:
                            fd = os.open(parent, flags)
                        else:
                            parent_fd = opened[parent.parent]
                            try:
                                os.mkdir(parent.name, 0o700, dir_fd=parent_fd)
                            except FileExistsError:
                                pass
                            else:
                                created_parents.append((parent_fd, parent.name))
                            fd = os.open(parent.name, flags, dir_fd=parent_fd)
                        descriptors.callback(os.close, fd)
                        opened[parent] = fd
                    parent_fd = opened[directory.parent]
                    os.mkdir(directory.name, 0o700, dir_fd=parent_fd)
                    identity = os.stat(directory.name, dir_fd=parent_fd, follow_symlinks=False)
                    created_leaves.append((parent_fd, directory.name, identity, shutil.rmtree))
                    fd = os.open(directory.name, flags, dir_fd=parent_fd)
                    descriptors.callback(os.close, fd)
                    if not os.path.samestat(identity, os.fstat(fd)):
                        raise ValueError(f"Owned cache path changed during allocation: {directory}")
                    opened[directory] = fd
                    os.fchmod(fd, 0o700)
                for directory in directories:
                    if (directory.resolve() != directory
                            or not os.path.samestat(directory.lstat(), os.fstat(opened[directory]))):
                        raise ValueError(f"Owned cache path changed during allocation: {directory}")
                return EnvConfig(workspace, paths, env_vals, mode, owned_paths=owned, home=home,
                                 home_contexts=contexts, home_cache=cache)
            except BaseException as failure:
                errors = []
                for fd, name, identity, remove in reversed(created_leaves):
                    try:
                        current = os.stat(name, dir_fd=fd, follow_symlinks=False)
                        if os.path.samestat(current, identity):
                            remove(name, dir_fd=fd)
                    except FileNotFoundError:
                        pass
                    except OSError as error:
                        errors.append(error)
                for fd, name in reversed(created_parents):
                    try:
                        os.rmdir(name, dir_fd=fd)
                    except OSError as error:
                        # Another build may already be using a shared parent.
                        if error.errno not in {errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST}:
                            errors.append(error)
                if errors:
                    raise ExceptionGroup("Could not roll back cache directories", errors) from failure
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
                document = Json.loads(body)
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
        if model is None:
            return True
        return any(candidate.provider == model.provider and candidate.api_format == model.api_format
                   and candidate.name == model.name
                   for candidate in models)


class HarnessConfigBuilder:
    def __init__(self, root, source=None):
        self.root = root
        self._name = "native" if source is None else source.name()
        self._options = {} if source is None else source.options()

    def validate(self) -> None:
        self.resolveFactory()
        Json.validate(self._options)

    def build(self) -> HarnessConfig:
        self.validate()
        return HarnessConfig(self._name, self._options)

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

    def default(self, target=None):
        return self.name(self._name if target is None else target, default=True)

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


class CliToolConfigBuilder:
    def __init__(self, root: AgentConfigBuilder, source: CliToolConfigBuilder | None = None):
        self.root = root
        self._tools = {} if source is None else source.tools()

    def add(self, tool_type: type[CliTool], *args, **kwargs) -> AgentConfigBuilder:
        from ..clits import CliTool

        if "cfg" in kwargs:
            raise TypeError("cfg is reserved by the framework and supplied by Agent")
        if (not isinstance(tool_type, type) or CliTool not in tool_type.__mro__
                or inspect.isabstract(tool_type)):
            raise TypeError("Tool must be a concrete CliTool subclass")
        name = tool_type.name
        if name in self._tools:
            raise ValueError(f"Duplicate CLI tool name: {name!r}")
        self._tools[name] = (tool_type, args, kwargs)
        return self.root

    def remove(self, name: str) -> AgentConfigBuilder:
        del self._tools[name]
        return self.root

    def clear(self) -> AgentConfigBuilder:
        self._tools.clear()
        return self.root

    def tools(self) -> dict[str, tuple[type[CliTool], tuple, dict]]:
        for name, (tool_type, _, kwargs) in self._tools.items():
            if (not isinstance(name, str) or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name) is None
                    or tool_type.name != name or "cfg" in kwargs):
                raise ValueError("Invalid CLI tool declaration")
        return {
            name: (tool_type, args, kwargs.copy())
            for name, (tool_type, args, kwargs) in self._tools.items()
        }

    def validate(self):
        declarations = self.tools()
        if not declarations:
            return declarations
        factory = self.root.harness.resolveFactory()
        if not factory.canExecuteCommands(self.root):
            raise ValueError("CLI tools require explicit Harness command execution permission")
        return declarations

    def build(self) -> CliToolConfig:
        declarations = self.validate()
        if not declarations:
            return CliToolConfig({}, None, {}, ())
        cache = EnvConfigBuilder.HOME_CACHE.absolute()
        socket_dir = cache / "clits" / secrets.token_hex(4)
        limit = 107 if sys.platform.startswith("linux") else 103
        for name in declarations:
            address = socket_dir / f"{name}.sock"
            if len(os.fsencode(address)) > limit:
                raise ValueError(f"CLI tool socket path is too long ({limit} bytes maximum): {address}")
        clients = Path(__file__).resolve().parents[1] / "clits"
        env = dict(os.environ) if self.root.env.mode() == "host" else {}
        env.update(self.root.env.env_vals())
        search_path = env.get("PATH", "")
        env_vals = {
            "PATH": os.pathsep.join((str(clients), search_path)) if search_path else str(clients),
            "AGENTRIG_TOOL": str(clients / "AGENTRIG_TOOL"),
            "AGENTRIG_TOOL_SOCKET_DIR": str(socket_dir),
            "AGENTRIG_TOOL_PYTHON": sys.executable,
            "AGENTRIG_TOOL_CLIENT": str(clients / "client.py"),
        }
        cli_paths = []
        if self.root.env.mode() == "sandbox":
            python = Path(sys.executable)
            dependencies = self.root.harness.resolveFactory().getPosixRuntimePaths(python)
            runtime = [clients, Path("/bin/sh"), python]
            import sysconfig
            for value in (sysconfig.get_path("stdlib"), sysconfig.get_path("platstdlib"),
                          sysconfig.get_config_var("LIBDIR"), sysconfig.get_config_var("LIBPL")):
                if isinstance(value, str) and value and Path(value).is_dir():
                    runtime.append(Path(value))
            cli_paths.extend((path, False) for entry in runtime for path in (entry, entry.resolve()))
            cli_paths.extend((path, False) for path in dependencies)
            cli_paths.append((socket_dir, True))
        return CliToolConfig(declarations, socket_dir, env_vals, tuple(cli_paths))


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
        factory = self.harness.resolveFactory()
        factory.canCfgBuilderWorks(self)

    def build(self) -> AgentConfig:
        factory = self.harness.resolveFactory()
        harness = self.harness.build()
        provider = self.provider.build()
        clits = self.clits.build()
        original_paths = self.env.paths()
        original_env = self.env.env_vals()
        merged_env = dict(original_env)
        merged_env.update(clits.env_vals)
        merged_paths = list(original_paths)
        merged_paths.extend(clits.cli_paths)
        try:
            factory.canCfgBuilderWorks(self)
            env = self.env.build(paths=tuple(merged_paths), env_vals=merged_env)
            return AgentConfig(harness=harness, provider=provider, env=env, builder=self, clits=clits)
        except BaseException:
            if "env" in locals():
                env.close()
            raise

    @classmethod
    def readHomeConfig(cls):
        # The model and library must come from the same atomic file snapshot.
        document = Json.readFile(EnvConfigBuilder.home() / "config.json")
        if not isinstance(document, dict) or set(document) - _HOME_CONFIG_KEYS:
            raise ValueError("Invalid configuration fields")
        entries = document.get("provider_config")
        if not isinstance(entries, list):
            raise ValueError("provider_config must be an array")
        providers = {spec.name: spec for spec in map(ProviderSpec.fromJson, entries)}
        if len(providers) != len(entries):
            raise ValueError("Duplicate provider name")
        builder = cls()
        builder.harness.default(document.get("default_harness"))
        saved_options = document.get("default_options")
        if saved_options is not None:
            if not isinstance(saved_options, dict):
                raise ValueError("Harness options must be a JSON object")
            builder.harness.options(saved_options)
        if "default_model" in document:
            value = document["default_model"]
            builder.provider.model(None if value is None else ModelSpec.fromJson(value))
        model = builder.provider.model()
        builder.provider.provider(providers.get(model.provider) if model is not None else None)
        return builder

    def writeHomeConfig(self, *, providers: Sequence[ProviderSpec] | None = None) -> None:
        home = EnvConfigBuilder.home()
        spec = self.provider.provider()
        model = self.provider.model()
        ProviderConfig(spec, model)
        library = {}
        if providers is not None:
            if not isinstance(providers, Sequence) or isinstance(providers, (str, bytes, bytearray)):
                raise ValueError("provider_config must be a sequence of ProviderSpec values")
            for entry in providers:
                if not isinstance(entry, ProviderSpec):
                    raise ValueError("provider_config must contain ProviderSpec values")
                if entry.name in library:
                    raise ValueError("Duplicate provider name")
                library[entry.name] = entry
            if spec is not None and library.get(spec.name) != spec:
                raise ValueError("Selected provider does not match provider_config")
        document = {
            "default_harness": self.harness.name(),
            "default_model": None if model is None else model.toJson(),
            "default_options": self.harness.options(),
        }
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Lock the directory so the lock survives atomic replacement of config.json.
        fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY)
        try:
            flock(fd, LOCK_EX)
            if providers is None:
                try:
                    library = {entry.name: entry for entry in self.getProviderList()}
                except FileNotFoundError:
                    pass
                if spec is not None:
                    library[spec.name] = spec
            if spec is None and model is not None and model.provider in library:
                raise ValueError("Native model provider conflicts with provider_config")
            document["provider_config"] = [entry.toJson() for entry in library.values()]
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
        providers = list(map(ProviderSpec.fromJson, entries))
        if len({entry.name for entry in providers}) != len(providers):
            raise ValueError("Duplicate provider name")
        return providers

    @classmethod
    def load(cls, path):
        document = Json.readFile(path)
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
        provider_raw = document["provider_config"]
        if isinstance(provider_raw, list):
            if len(provider_raw) > 1:
                raise ValueError("Legacy provider_config contains multiple entries; select one provider first")
            spec = ProviderSpec.fromJson(provider_raw[0]) if provider_raw else None
        else:
            spec = None if provider_raw is None else ProviderSpec.fromJson(provider_raw)
        model_raw = document["model"]
        model = None if model_raw is None else ModelSpec.fromJson(model_raw)
        builder = cls()
        builder.env.workspace(workspace).env.paths(paths).env.env_vals(env["env_vals"]).env.mode(env["mode"])
        builder.harness.name(harness.name).harness.options(harness_doc["options"])
        builder.provider.provider(spec)
        builder.provider.model(model)
        return builder

    def save(self, path):
        workspace = self.env.workspace()
        paths = self.env.paths()
        env_vals = self.env.env_vals()
        mode = self.env.mode()
        harness = HarnessConfig(self.harness.name(), self.harness.options())
        provider = self.provider.provider()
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
            "provider_config": None if provider is None else provider.toJson(),
            "model": None if model is None else model.toJson(),
        }
        Json.writeFile(path, document)
