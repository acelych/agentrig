"""OpenCode execution and product construction."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
import warnings
from uuid import uuid4

from ...base import Harness, HarnessFactory, RequiredPath
from ....utils.config import ApiFormat, ModelSpec
from ....utils.context import Answer
from .serializer import OpenCodeContext, OpenCodeSerializer


class OpenCodeHarness(Harness):
    """Import a fresh session, run it, and export the resulting history."""

    def _run(self, execution, context, result, on_turn=None):
        model = self.cfg.model()
        options = self.cfg.harness.options
        agent = options.get("agent", "build")
        provider_id = model.provider if model else "opencode"
        model_id = model.name if model else "default"
        environment = self.cfg.env.runtime_env_vals()
        executable = OpenCodeHarnessFactory.executable(environment)
        if executable is None:
            return result.markFailed("OpenCode executable is unavailable")
        program = str(executable)
        self._projectMetadata(context, agent, provider_id, model_id)
        try:
            overlay = self._overlay(environment, options, model, agent, context)
        except (ValueError, TypeError, AttributeError):
            return result.markFailed("Invalid OpenCode configuration overlay")
        cache_root = (self.cfg.env.home_cache / "opencode").absolute()
        private_cache = self.cfg.env.mode == "sandbox"
        if private_cache:
            caches = [path for path in self.cfg.env.owned_paths
                      if path.parent.name == "opencode" and path.name.startswith("agent-")]
            if len(caches) != 1:
                return result.markFailed("OpenCode sandbox requires one private cache grant")
            cache = caches[0]
        else:
            cache = cache_root
        run_dir = None
        try:
            error = self._prepareCache(cache, private_cache)
            if error:
                return result.markFailed(error)
            run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=cache))
            env, filename = self._prepareFiles(run_dir, private_cache, options, context, overlay)
            if filename is None:
                return result.markFailed("Invalid OpenCode instructions")
            return self._executeSession(execution, context, result, on_turn, program, env, filename, options, agent, model)
        finally:
            self._cleanup(run_dir)
            try:
                self._emit(context, result, on_turn)
            except NotImplementedError as error:
                if result.status not in ("failed", "cancelled"):
                    result.markFailed(str(error) or type(error).__name__)
            except KeyboardInterrupt:
                result.markCancelled()
            except BaseException as error:
                result.markFailed(f"{type(error).__name__}: {error}")
                if not isinstance(error, Exception):
                    raise

    @staticmethod
    def _projectMetadata(context, agent, provider_id, model_id):
        for message in context.document["messages"]:
            info = message["info"]
            info["agent"] = agent
            if info["role"] == "user":
                info["model"] = {"providerID": provider_id, "modelID": model_id}
            else:
                info.update({"mode": agent, "providerID": provider_id, "modelID": model_id})

    def _overlay(self, environment, options, model, agent, context):
        overlay = json.loads(environment.get("OPENCODE_CONFIG_CONTENT", "{}"))
        if not isinstance(overlay, dict):
            raise ValueError
        if model and self.cfg.provider_config.providers:
            provider = self.cfg.provider_config.require(model.provider)
            models = {item.name: item for item in provider.models}
            models[model.name] = model
            projected = {}
            for item in models.values():
                entry = {"name": item.name}
                limit = {}
                if item.context_window is not None:
                    limit["context"] = item.context_window
                if item.max_tokens is not None:
                    limit["output"] = item.max_tokens
                if limit:
                    entry["limit"] = limit
                efforts = [effort for effort in item.efforts if effort in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}]
                if efforts:
                    entry["variants"] = {effort: {"reasoningEffort": effort} for effort in efforts}
                projected[item.name] = entry
            overlay.setdefault("provider", {})[model.provider] = {
                "npm": "@ai-sdk/openai" if model.api_format == ApiFormat.OPENAI else "@ai-sdk/openai-compatible",
                "options": {"baseURL": provider.gateway, "apiKey": provider.api_key}, "models": projected}
        permissions = self._permissions(options.get("permissions", "deny"))
        overlay["permission"] = permissions
        overlay.setdefault("agent", {}).setdefault(agent, {})["permission"] = deepcopy(permissions)
        if options.get("promptMode", "append") == "replace":
            overlay.setdefault("agent", {}).setdefault(agent, {}).update({"mode": "primary", "prompt": context.system})
        return overlay

    @staticmethod
    def _prepareCache(cache, private_cache):
        if any(path.is_symlink() for path in (cache, *cache.parents)):
            return "OpenCode cache requires a non-symlink directory"
        if private_cache and not cache.exists():
            cache.mkdir(parents=True, mode=0o700)
        elif not private_cache:
            cache.mkdir(parents=True, exist_ok=True, mode=0o700)
        if any(path.is_symlink() for path in (cache, *cache.parents)) or not cache.is_dir():
            return "OpenCode cache requires a non-symlink directory"
        if private_cache and any(cache.iterdir()):
            return "OpenCode private cache contains stale run data"

    @staticmethod
    def _prepareFiles(run_dir, private_cache, options, context, overlay):
        env = {}
        if private_cache:
            for key, name in (("HOME", "home"), ("XDG_CONFIG_HOME", "config"),
                              ("XDG_DATA_HOME", "data"), ("XDG_CACHE_HOME", "cache"),
                              ("XDG_STATE_HOME", "state"), ("TMPDIR", "tmp")):
                directory = run_dir / name
                directory.mkdir(mode=0o700)
                env[key] = str(directory)
        if options.get("promptMode", "append") == "append":
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=run_dir, prefix="opencode-guidance-", delete=False) as stream:
                guidance_file = Path(stream.name)
                stream.write(context.system)
            instructions = overlay.setdefault("instructions", [])
            if not isinstance(instructions, list) or any(not isinstance(item, str) for item in instructions):
                return env, None
            instructions.append(str(guidance_file))
        env["OPENCODE_CONFIG_CONTENT"] = json.dumps(overlay, ensure_ascii=False)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=run_dir, prefix="opencode-context-", suffix=".json", delete=False) as stream:
            filename = Path(stream.name)
            json.dump(context.document, stream, ensure_ascii=False)
        return env, filename

    def _executeSession(self, execution, context, result, on_turn, program, env, filename, options, agent, model):
        probe = execution.execute([program, "--version"], timeout=10, env=env)
        match = OpenCodeHarnessFactory.VERSION_PATTERN.fullmatch((probe.stdout or probe.stderr).strip())
        if probe.status == "cancelled":
            return result.markCancelled()
        if probe.status == "timed_out":
            return result.markFailed("OpenCode version probe timed out after 10 seconds")
        if probe.status == "exited" and probe.returncode != 0:
            return result.markFailed(f"OpenCode version probe exited with code {probe.returncode}")
        if probe.status != "exited" or probe.returncode != 0 or match is None or tuple(map(int, match.groups())) < (1, 19, 4):
            return result.markFailed("OpenCode version probe failed")
        imported = execution.execute([program, "import", str(filename)], timeout=30, env=env)
        if imported.status == "cancelled":
            return result.markCancelled()
        if imported.status != "exited" or imported.returncode != 0 or imported.stdout.strip() != f"Imported session: {context.session_id}":
            return result.markFailed("OpenCode session import failed")
        command = self._runCommand(program, context, options, agent, model)

        def receive(line):
            self._receive(line, context, result, on_turn)

        run = execution.execute(command, env=env, on_stdout=receive)
        if run.status == "cancelled":
            return result.markCancelled()
        exported = execution.execute([program, "export", context.session_id], timeout=30, env=env)
        if exported.status == "cancelled":
            return result.markCancelled()
        export_error = exported.status != "exited" or exported.returncode != 0
        if not export_error:
            try:
                context.readExport(json.loads(exported.stdout))
            except (ValueError, TypeError, NotImplementedError):
                export_error = True
            try:
                self._emit(context, result, on_turn)
            except (ValueError, TypeError, NotImplementedError):
                export_error = True
        messages = [item for item in context.document["messages"] if item["info"].get("role") == "assistant" and item["info"]["id"] not in context.existing_ids]
        finish = messages[-1]["info"].get("finish") if messages else None
        if run.status != "exited" or run.returncode != 0 or context.event_error or export_error or finish != "stop":
            return result.markFailed("OpenCode run or session did not finish successfully")
        return result.markSucceeded()

    @staticmethod
    def _runCommand(program, context, options, agent, model):
        command = [program, "run", "--format", "json", "--thinking", "--dir", str(context.workspace), "--session", context.session_id]
        if "agent" in options or options.get("promptMode") == "replace":
            command.extend(["--agent", agent])
        if model:
            command.extend(["--model", f"{model.provider}/{model.name}"])
            if model.effort:
                command.extend(["--variant", model.effort])
        command.append(context.message)
        return command

    def _emit(self, context, result, on_turn):
        while True:
            turns = self.serializer.deserialize(context)
            if not turns:
                break
            for turn in turns:
                if isinstance(turn, Answer):
                    result.appendText(turn.content)
                if on_turn is not None:
                    on_turn(turn)

    def _receive(self, line, context, result, on_turn):
        if not line.strip():
            return
        try:
            context.readEvent(line)
            self._emit(context, result, on_turn)
        except (ValueError, TypeError, NotImplementedError):
            context.event_error = True

    @staticmethod
    def _cleanup(run_dir):
        if run_dir is not None:
            try:
                shutil.rmtree(run_dir)
            except OSError as error:
                try:
                    warnings.warn(f"Failed to remove OpenCode run directory: {error}", ResourceWarning)
                except Warning:
                    pass

    @classmethod
    def _permissions(cls, value):
        if isinstance(value, Mapping):
            result = {"*": "deny"}
            result.update({key: cls._permissions(item) for key, item in value.items()})
            return result
        if value not in ("allow", "deny"):
            raise ValueError("Invalid non-interactive permission")
        return value


class OpenCodeHarnessFactory(HarnessFactory):
    """Create the OpenCode product family."""

    name = "opencode"
    VERSION_PATTERN = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

    @classmethod
    def default(cls, builder):
        env = dict(os.environ) if builder.env.mode() == "host" else {}
        env.update(builder.env.env_vals())
        has_explicit = "OPENCODE_CONFIG" in env
        explicit = env.get("OPENCODE_CONFIG")
        if has_explicit:
            if not isinstance(explicit, str) or not explicit.strip():
                raise ValueError("OpenCode explicit configuration path is invalid")
            path = Path(explicit)
        else:
            xdg = env.get("XDG_CONFIG_HOME")
            candidates = ([Path(xdg) / "opencode" / "opencode.json"] if xdg else [])
            home = env.get("HOME")
            if home:
                candidates.append(Path(home) / ".config" / "opencode" / "opencode.json")
            path = next((candidate for candidate in candidates if candidate.exists()), None)

        options = {"permissions": "deny"}
        if path is None:
            warnings.warn("OpenCode configuration was not found; permissions default to deny", stacklevel=2)

        document = cls._readDefaultDocument(path)
        agent = document.get("agent")
        if isinstance(agent, str) and agent.strip():
            options["agent"] = agent
        if "permission" in document:
            try:
                options["permissions"] = cls._safePermissions(document["permission"])
            except ValueError:
                warnings.warn("Invalid OpenCode permission; permissions default to deny", stacklevel=2)
        selected = cls._defaultModel(document, path, builder, env)
        builder.provider.providers({})
        builder.harness.name(cls.name)
        builder.model(selected)
        builder.harness.options(options)

    @staticmethod
    def _jsonPairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate JSON key")
            result[key] = value
        return result

    @staticmethod
    def _invalidConstant(value):
        raise ValueError("invalid JSON constant")

    @classmethod
    def _readDefaultDocument(cls, path):
        document = {}
        if path is not None:
            try:
                if not path.is_file():
                    raise ValueError("not a regular file")
                document = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=cls._jsonPairs,
                                      parse_constant=cls._invalidConstant)
                if not isinstance(document, dict):
                    raise ValueError("not an object")
            except (OSError, UnicodeError, ValueError):
                raise ValueError("OpenCode configuration is not a readable valid JSON object") from None

        return document

    @classmethod
    def _safePermissions(cls, value):
        if isinstance(value, dict):
            if any(not isinstance(key, str) or not key for key in value):
                raise ValueError("invalid permission key")
            return {key: cls._safePermissions(item) for key, item in value.items()}
        if value == "ask":
            warnings.warn("OpenCode ask permission was changed to deny", stacklevel=2)
            return "deny"
        if value in ("allow", "deny"):
            return value
        raise ValueError("invalid permission")

    @classmethod
    def _defaultModel(cls, document, path, builder, env):
        model = document.get("model")
        selected = None
        if model is None and path is not None:
            warnings.warn("OpenCode configuration does not declare a default model", stacklevel=3)
        elif model is not None:
            if builder.env.mode() == "sandbox":
                warnings.warn(
                    "OpenCode model discovery is skipped during sandbox configuration",
                    stacklevel=3,
                )
            else:
                variant = document.get("variant")
                if isinstance(model, str) and "/" in model and (variant is None or isinstance(variant, str)):
                    provider, name = model.split("/", 1)
                    try:
                        discovery_env = dict(env)
                        discovery_env["OPENCODE_CONFIG"] = str(path)
                        selected = next((item for item in cls._providedModelList(discovery_env)
                                         if item.provider == provider and item.name == name), None)
                        if selected is not None and variant is not None:
                            selected = selected.selectEffort(variant)
                    except (ValueError, TypeError, RuntimeError, OSError):
                        selected = None
                if selected is None:
                    warnings.warn("OpenCode default model or variant could not be matched", stacklevel=3)
        return selected

    @staticmethod
    def executable(env_vals):
        found = shutil.which("opencode", path=env_vals.get("PATH", ""))
        if found is None:
            return None
        path = Path(found)
        return path if path.is_file() and os.access(path, os.X_OK) else None

    @classmethod
    def validate(cls, builder):
        """Require an executable OpenCode on PATH and valid static configuration.

        Host mode verifies OpenCode >= 1.19.4 with a bounded probe during
        validation. Sandbox mode defers that probe to each Harness run, where
        it executes through the configured Execution boundary.

        A provider map requires a selected model with matching provider and API
        format; without providers OpenCode may use its native configuration.
        Options are agent (nonempty text), promptMode (append or replace), and
        permissions (allow/deny or recursively nested native objects).
        With an explicit provider, selected efforts must be one of none,
        minimal, low, medium, high, xhigh or max so the overlay can rebuild them as
        reasoningEffort. Without providers, OpenCode resolves the selected
        effort from its native catalog and receives it through --variant.
        Environment PATH selects the executable; OPENCODE_CONFIG and
        OPENCODE_DB identify explicit native resources.
        """
        options = builder.harness.options()
        provided = ["harness.options"] if options else []
        invalid = []
        cls._validateOptions(options, invalid)
        cls._validateModel(builder, provided, invalid)
        cls._validateExecutable(builder, provided, invalid)
        if invalid:
            raise ValueError(f"OpenCode configuration: provided fields {sorted(provided)}; missing or invalid fields {sorted(set(invalid))}")

    @staticmethod
    def _validateOptions(options, invalid):
        if set(options) - {"agent", "promptMode", "permissions"}:
            invalid.append("harness.options")
        if "agent" in options and (not isinstance(options["agent"], str) or not options["agent"].strip()):
            invalid.append("harness.options.agent")
        if "promptMode" in options and options["promptMode"] not in ("append", "replace"):
            invalid.append("harness.options.promptMode")
        def permissions(value):
            if isinstance(value, str):
                return value in ("allow", "deny")
            return isinstance(value, Mapping) and all(isinstance(k, str) and bool(k) and permissions(v) for k, v in value.items())
        if "permissions" in options and not permissions(options["permissions"]):
            invalid.append("harness.options.permissions")

    @staticmethod
    def _validateModel(builder, provided, invalid):
        providers = builder.provider.providers()
        model = builder.model()
        if providers:
            provided.append("provider.providers")
        if model is not None:
            provided.append("model")
        if providers and model is None:
            invalid.append("model")
        elif providers and (model.provider not in providers or providers[model.provider].api_format != model.api_format):
            invalid.extend(("model.provider", "model.api_format"))
        if model is not None and model.effort is not None and providers:
            if model.effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}:
                invalid.append("model.effort")

    @classmethod
    def _validateExecutable(cls, builder, provided, invalid):
        env = builder.env.env_vals()
        environment = dict(os.environ) if builder.env.mode() == "host" else {}
        environment.update(env)
        executable = cls.executable(environment)
        if executable is None:
            invalid.append("opencode executable")
        else:
            provided.append("opencode executable")
            if builder.env.mode() == "host":
                try:
                    probe = subprocess.run([str(executable), "--version"], capture_output=True, text=True,
                                           timeout=10, env=environment, check=False)
                    match = cls.VERSION_PATTERN.fullmatch((probe.stdout or probe.stderr).strip())
                    if probe.returncode or match is None or tuple(map(int, match.groups())) < (1, 19, 4):
                        invalid.append("opencode version")
                    else:
                        provided.append("opencode version")
                except (OSError, subprocess.SubprocessError):
                    invalid.append("opencode version")

    @classmethod
    def getProvidedModelList(cls):
        return cls._providedModelList(dict(os.environ))

    @classmethod
    def _providedModelList(cls, env_vals):
        executable = cls.executable(env_vals)
        if executable is None:
            raise RuntimeError("OpenCode model discovery failed")
        try:
            process = subprocess.run([str(executable), "models", "--verbose"], capture_output=True,
                                     text=True, timeout=30, check=False, env=dict(env_vals))
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("OpenCode model discovery failed") from None
        if process.returncode:
            raise RuntimeError("OpenCode model discovery failed")
        text = process.stdout
        decoder = json.JSONDecoder(object_pairs_hook=cls._jsonPairs, parse_constant=cls._invalidConstant)
        models = []
        seen = set()
        index = 0
        while index < len(text):
            while index < len(text) and text[index].isspace():
                index += 1
            if index == len(text):
                break
            newline = text.find("\n", index)
            if newline < 0:
                raise ValueError("Invalid OpenCode model listing identity")
            identity = text[index:newline].strip()
            if "/" not in identity:
                raise ValueError("Invalid OpenCode model listing identity")
            provider, name = identity.split("/", 1)
            if not provider or not name or (provider, name) in seen:
                raise ValueError("Invalid or duplicate OpenCode model identity")
            seen.add((provider, name))
            index = newline + 1
            while index < len(text) and text[index].isspace():
                index += 1
            try:
                value, index = decoder.raw_decode(text, index)
            except ValueError:
                raise ValueError("Invalid OpenCode model listing metadata") from None
            if not isinstance(value, dict) or value.get("providerID") != provider or value.get("id") != name:
                raise ValueError("Invalid OpenCode model metadata")
            api = value.get("api")
            if not isinstance(api, dict) or not isinstance(api.get("npm"), str) or not api["npm"]:
                raise ValueError("Invalid OpenCode model metadata")
            npm = api.get("npm")
            if npm == "@ai-sdk/openai":
                api_format = ApiFormat.OPENAI
            elif npm == "@ai-sdk/openai-compatible":
                api_format = ApiFormat.OPENAI_COMPATIBLE
            else:
                continue
            limits, variants = value.get("limit"), value.get("variants", {})
            if not isinstance(limits, dict) or not isinstance(variants, dict):
                raise ValueError("Invalid OpenCode model metadata")
            if any(type(limits.get(key)) is not int or limits[key] <= 0 for key in ("context", "output")) or any(not isinstance(key, str) or not key or not isinstance(item, dict) for key, item in variants.items()):
                raise ValueError("Invalid OpenCode model limits or variants")
            models.append(ModelSpec(provider, api_format, name, tuple(variants), None, limits["context"], limits["output"]))
        return tuple(models)

    @classmethod
    def getHarnessOptions(cls):
        return {"permissions": {"bash": "allow"}}

    @classmethod
    def getRequiredPaths(cls, env_vals, home_cache):
        found = cls.executable(env_vals)
        if found is None:
            raise FileNotFoundError("OpenCode executable is unavailable")
        paths = list(cls.getPosixRuntimePaths(found))
        if env_vals.get("OPENCODE_CONFIG"):
            path = Path(env_vals["OPENCODE_CONFIG"])
            if not path.is_file():
                raise ValueError("OPENCODE_CONFIG must identify a regular file")
            paths.append(RequiredPath(path))
            paths.append(RequiredPath(path.resolve()))
        db = env_vals.get("OPENCODE_DB")
        if db and db != ":memory:":
            path = Path(db)
            parent = path.parent
            if not parent.is_dir() or any(p.is_symlink() for p in (parent, *parent.parents)):
                raise ValueError("OPENCODE_DB requires a non-symlink state directory")
            allowed = {path.name, *(path.name + suffix for suffix in ("-wal", "-shm", "-journal"))}
            for entry in parent.iterdir():
                if entry.name not in allowed or entry.is_symlink() or not stat.S_ISREG(entry.lstat().st_mode):
                    raise ValueError("OPENCODE_DB state directory contains an undeclared resource")
            paths.append(RequiredPath(parent, True))
        root = Path(home_cache).absolute() / "opencode"
        cache = root / f"agent-{uuid4().hex}"
        while cache.exists() or cache.is_symlink():
            cache = root / f"agent-{uuid4().hex}"
        paths.append(RequiredPath(cache, True, True))
        return tuple(dict.fromkeys(paths))

    @classmethod
    def createHarness(cls, config):
        return OpenCodeHarness(config, OpenCodeSerializer())
