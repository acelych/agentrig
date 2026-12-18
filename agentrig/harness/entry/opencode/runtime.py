"""OpenCode execution and product construction."""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from fnmatch import fnmatchcase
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

from ...base import Harness, HarnessFactory
from ....utils.config import ApiFormat, ModelSpec
from ....utils.misc import Json, Status
from .serializer import OpenCodeContext, OpenCodeSerializer


class OpenCodeHarness(Harness):
    """Import a fresh session, run it, and export the resulting history."""

    def run(self, execution, hctx, emit) -> Status:
        media_types = {"image/png": "image", "image/jpeg": "image", "image/webp": "image", "application/pdf": "pdf"}
        unsupported = {"image": Status.UNSUPPORTED_IMAGE, "pdf": Status.UNSUPPORTED_PDF}

        def finalStatus(messages, modalities):
            assistants = [item["info"] for item in messages if isinstance(item, dict)
                          and isinstance(item.get("info"), dict) and item["info"].get("role") == "assistant"]
            errors = [info["error"] for info in assistants if info.get("error") is not None]
            if errors:
                if all(isinstance(error, dict) and error.get("name") == "MessageAbortedError" for error in errors):
                    return Status.CANCELLED
                codes = []
                for error in errors:
                    if not isinstance(error, dict) or error.get("name") != "APIError":
                        return Status.FAILED
                    try:
                        codes.append(Json.loads(error["data"]["responseBody"])["error"]["code"])
                    except (KeyError, TypeError, ValueError):
                        return Status.FAILED
                for modality in modalities:
                    if all(code in (f"unsupported_{modality}", f"{modality}_not_supported") for code in codes):
                        return unsupported[modality]
                return Status.FAILED
            final = messages[-1].get("info") if messages and isinstance(messages[-1], dict) else None
            if not isinstance(final, dict):
                return None
            if (final.get("role") == "assistant" and final.get("summary") is not True
                    and final.get("finish") == "stop"):
                return Status.SUCCEEDED
            return None

        def recoverChildren(messages, cleanup):
            pending = [(hctx.session_id, messages, hctx.observed_parts)]
            attempted = {hctx.session_id}
            while pending:
                parent, messages, observed = pending.pop()
                users = set()
                for item in messages:
                    if not isinstance(item, dict) or not isinstance(info := item.get("info"), dict):
                        continue
                    owner = info.get("id")
                    if info.get("sessionID") != parent or not isinstance(owner, str) or not owner:
                        continue
                    if info.get("role") == "user":
                        users.add(owner)
                        continue
                    if (info.get("role") != "assistant" or info.get("summary") is True
                            or not isinstance(info.get("parentID"), str) or info["parentID"] not in users
                            or not isinstance(parts := item.get("parts"), list)):
                        continue
                    for part in parts:
                        if (not isinstance(part, dict) or part.get("type") != "tool" or part.get("tool") != "task"
                                or part.get("messageID") != owner or part.get("sessionID") != parent
                                or not isinstance(part_id := part.get("id"), str) or not part_id
                                or not isinstance(part.get("callID"), str) or not part["callID"]
                                or not isinstance(state := part.get("state"), dict)
                                or state.get("status") not in ("running", "completed", "error")
                                or not isinstance(request := state.get("input"), dict)
                                or any(not isinstance(request.get(key), str)
                                       for key in ("subagent_type", "description", "prompt"))
                                or not isinstance(metadata := state.get("metadata"), dict)
                                or metadata.get("parentSessionId", parent) != parent):
                            continue
                        witness = observed.get((owner, part_id))
                        if witness is not None and not hctx.jsonEqual(witness, part):
                            continue
                        child = metadata.get("sessionId")
                        if not isinstance(child, str) or not re.fullmatch(r"ses_[A-Za-z0-9]+", child) or child in attempted:
                            continue
                        attempted.add(child)
                        response = execution.execute([program, "export", child], timeout=30, env=env, **cleanup)
                        if response.status.base() is Status.CANCELLED:
                            return
                        if response.status is not Status.SUCCEEDED:
                            continue
                        try:
                            document = Json.loads(response.stdout)
                            if (not isinstance(document, dict) or not isinstance(header := document.get("info"), dict)
                                    or header.get("id") != child or header.get("parentID") != parent
                                    or not isinstance(child_messages := document.get("messages"), list)):
                                continue
                            child_document = {"info": header, "messages": child_messages}
                            if "persist" in document:
                                child_document["persist"] = document["persist"]
                            fragment = OpenCodeContext(child_document, None, None, hctx.workspace)
                        except (ValueError, TypeError):
                            continue
                        try:
                            emit(fragment, session_id=child)
                        except (EOFError, NotImplementedError, ValueError, TypeError):
                            # The base delivers the valid prefix. Call outcomes come from parent receipts.
                            pass
                        pending.append((child, child_messages, {}))

        model = self.cfg.provider.model
        options = self.cfg.harness.options
        agent = options.get("agent", "build")
        provider_id = model.provider if model else "opencode"
        model_id = model.name if model else "default"
        current_files = hctx.message[:-1] if isinstance(hctx.message, list) else []
        expected_modalities = {}
        for message in hctx.document["messages"]:
            for part in message["parts"]:
                files = (part,) if part["type"] == "file" else part.get("state", {}).get("attachments", ())
                for file in files:
                    expected_modalities.setdefault(media_types[file["mime"]])
        for file in current_files:
            expected_modalities.setdefault(media_types[file["mime"]])
        if self.cfg.env.mode == "sandbox":
            roots = [hctx.workspace, *(path for path, _ in self.cfg.env.paths)]
            for file in current_files:
                path = Path(file["path"])
                if not any(path.is_relative_to(root.resolve()) for root in roots):
                    return Status.UNSUPPORTED
        environment = self.cfg.env.getEnv()
        executable = OpenCodeHarnessFactory.executable(environment)
        if executable is None:
            return Status.FAILED
        program = str(executable)
        try:
            overlay = Json.loads(environment.get("OPENCODE_CONFIG_CONTENT", "{}"))
            if not isinstance(overlay, dict):
                raise ValueError
            projected = {}
            if self.cfg.provider.spec is not None:
                provider = self.cfg.provider.spec
                models = {item.name: item for item in provider.models}
                models[model.name] = model
                for item in models.values():
                    entry = {"name": item.name}
                    limit = {}
                    if item.context_window is not None:
                        limit["context"] = item.context_window
                    if item.max_tokens is not None:
                        limit["output"] = item.max_tokens
                    if limit:
                        entry["limit"] = limit
                    efforts = [effort for effort in item.efforts
                               if effort in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}]
                    if efforts:
                        entry["variants"] = {effort: {"reasoningEffort": effort} for effort in efforts}
                    projected[item.name] = entry
                provider_options = {"baseURL": provider.gateway, "apiKey": provider.api_key}
                if provider.headers:
                    provider_options["headers"] = dict(provider.headers)
                native = overlay.setdefault("provider", {}).setdefault(model.provider, {})
                native.update({
                    "npm": "@ai-sdk/openai" if model.api_format == ApiFormat.OPENAI else "@ai-sdk/openai-compatible",
                    "options": provider_options,
                })
            # Project the frozen policy in rule order. OpenCode uses the last match.
            policy = options.get("permissions", "deny")
            if isinstance(policy, str):
                policy = {"*": policy}
            permissions = {} if "*" in policy else {"*": "deny"}
            for tool, rule in policy.items():
                if tool != "question":
                    if isinstance(rule, Mapping):
                        rule = dict(rule) if "*" in rule else {"*": "deny", **rule}
                    permissions[tool] = rule
            permissions["question"] = "deny"
            overlay["permission"] = permissions
            overlay.setdefault("agent", {}).setdefault(agent, {})["permission"] = deepcopy(permissions)
            if options.get("promptMode") == "replace" and hctx.system is not None:
                overlay.setdefault("agent", {}).setdefault(agent, {}).update(
                    {"mode": "primary", "prompt": hctx.system},
                )
        except (ValueError, TypeError, AttributeError):
            return Status.FAILED
        private_cache = self.cfg.env.mode == "sandbox"
        if private_cache:
            cache, = self.cfg.env.owned_paths
        else:
            cache = (self.cfg.env.home_cache / "opencode").absolute()
        run_dir = None
        try:
            if not private_cache:
                if any(path.is_symlink() for path in (cache, *cache.parents)):
                    return Status.FAILED
                cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            if any(path.is_symlink() for path in (cache, *cache.parents)) or not cache.is_dir():
                return Status.FAILED
            if private_cache and any(cache.iterdir()):
                return Status.FAILED
            run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=cache))
            env = {"OPENCODE_DISABLE_PRUNE": "1", "npm_config_offline": str(options["npmOffline"]).lower()}
            if "OPENCODE_DB" not in environment:
                env["OPENCODE_DB"] = str(run_dir / "session.db")
            if private_cache:
                for key, name in (("HOME", "home"), ("XDG_CONFIG_HOME", "config"),
                                  ("XDG_DATA_HOME", "data"), ("XDG_CACHE_HOME", "cache"),
                                  ("XDG_STATE_HOME", "state"), ("TMPDIR", "tmp")):
                    directory = run_dir / name
                    directory.mkdir(mode=0o700)
                    env[key] = str(directory)
            # --auto handles residual asks. Keep denies and following exceptions
            # at session priority so a host rule cannot reopen a denied action.
            rules = []
            home = (env.get("HOME", environment.get("HOME")) if os.name != "nt"
                    else environment.get("USERPROFILE"))
            for tool, rule in permissions.items():
                patterns = {"*": rule} if isinstance(rule, str) else rule
                for pattern, action in patterns.items():
                    if not rules and action == "allow":
                        continue
                    prefix = ("~" if pattern == "~" or pattern.startswith("~/")
                              else "$HOME" if pattern.startswith("$HOME") else "")
                    if prefix:
                        if not home:
                            if os.name == "posix":
                                import pwd
                                home = pwd.getpwuid(os.geteuid()).pw_dir
                            else:
                                home = str(Path.home())
                        pattern = home + pattern[len(prefix):]
                    rules.append({"permission": tool, "pattern": pattern, "action": action})
            hctx.document["info"]["permission"] = rules
            if options.get("promptMode", "append") == "append" and hctx.system is not None:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=run_dir,
                                                 prefix="opencode-guidance-", delete=False) as stream:
                    guidance_file = Path(stream.name)
                    stream.write(hctx.system)
                instructions = overlay.setdefault("instructions", [])
                if not isinstance(instructions, list) or any(not isinstance(item, str) for item in instructions):
                    return Status.FAILED
                instructions.append(str(guidance_file))
            env["OPENCODE_CONFIG_CONTENT"] = json.dumps(overlay, ensure_ascii=False)
            probe = execution.execute([program, "--version"], timeout=10, env=env)
            match = OpenCodeHarnessFactory.VERSION_PATTERN.fullmatch((probe.stdout or probe.stderr).strip())
            if probe.status is Status.CANCELLED:
                return Status.CANCELLED
            if probe.status is Status.TIMEOUT:
                return Status.TIMEOUT
            if probe.status is not Status.SUCCEEDED or match is None or tuple(map(int, match.groups())) < (1, 19, 4):
                return Status.FAILED
            catalog = {}
            may_read = False
            for rule, value in permissions.items():
                pattern = rule.removesuffix(" *").replace("[", "[[]")
                if os.name == "nt":
                    pattern = pattern.lower()
                actions = value.values() if isinstance(value, dict) else (value,)
                if "allow" in actions and any(fnmatchcase(tool, pattern) for tool in ("read", "task")):
                    may_read = True
                    break
            needs_media = bool(expected_modalities) or may_read
            if needs_media:
                listing = execution.execute([program, "models", "--verbose"], timeout=30, env=env)
                if listing.status is not Status.SUCCEEDED:
                    return listing.status
                try:
                    # The verbose command prints identity lines and indented JSON objects.
                    for record in re.split(r"(?m)(?<=^})\r?\n(?=\S)", listing.stdout.strip()):
                        if not record:
                            continue
                        identity, _, metadata = record.partition("\n")
                        item = Json.loads(metadata)
                        key = (item["providerID"], item["id"])
                        inputs = item["capabilities"]["input"]
                        if (identity.rstrip("\r") != "/".join(key) or key in catalog
                                or not isinstance(inputs, dict)):
                            return Status.FAILED
                        catalog[key] = inputs
                except (KeyError, TypeError, ValueError):
                    return Status.FAILED
            if projected:
                explicit_models = native.setdefault("models", {})
                if not isinstance(explicit_models, dict):
                    return Status.FAILED
                for name, entry in projected.items():
                    explicit = explicit_models.get(name, {})
                    if not isinstance(explicit, dict):
                        return Status.FAILED
                    if needs_media and (provider_id, name) not in catalog and "modalities" not in explicit:
                        entry["modalities"] = {"input": ["text", "image", "pdf"], "output": ["text"]}
                        catalog[(provider_id, name)] = {"image": True, "pdf": True}
                    explicit_models[name] = {**explicit, **entry}
                env["OPENCODE_CONFIG_CONTENT"] = json.dumps(overlay, ensure_ascii=False)
            if expected_modalities:
                if model is None:
                    config = execution.execute([program, "debug", "config"], timeout=30, env=env)
                    if config.status is not Status.SUCCEEDED:
                        return config.status
                    try:
                        effective = Json.loads(config.stdout)
                        if not isinstance(effective, dict):
                            return Status.FAILED
                        agents = effective.get("agent", {})
                        selected = agents.get(options.get("agent", effective.get("default_agent", agent)), {})
                        native_model = selected.get("model", effective.get("model"))
                    except (ValueError, TypeError, AttributeError):
                        return Status.FAILED
                    if not isinstance(native_model, str) or "/" not in native_model:
                        return Status.UNSUPPORTED
                    provider_id, model_id = native_model.split("/", 1)
                inputs = catalog.get((provider_id, model_id), {})
                for modality in expected_modalities:
                    if type(inputs.get(modality)) is not bool:
                        return Status.UNSUPPORTED
                    if not inputs[modality]:
                        return unsupported[modality]
            for message in hctx.document["messages"]:
                info = message["info"]
                if not info.get("summary"):
                    info["agent"] = agent
                if info["role"] == "user":
                    info["model"] = {"providerID": provider_id, "modelID": model_id}
                else:
                    info.update({"mode": info["agent"], "providerID": provider_id, "modelID": model_id})
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=run_dir,
                                             prefix="opencode-context-", suffix=".json", delete=False) as stream:
                filename = Path(stream.name)
                json.dump(hctx.document, stream, ensure_ascii=False)
            imported = execution.execute([program, "import", str(filename)], timeout=30, env=env)
            if imported.status in (Status.CANCELLED, Status.TIMEOUT):
                return imported.status
            if (imported.status is not Status.SUCCEEDED
                    or imported.stdout.strip() != f"Imported session: {hctx.session_id}"):
                return Status.FAILED
            command = [program, "run", "--format", "json", "--thinking", "--auto", "--dir",
                       str(hctx.workspace), "--session", hctx.session_id]
            if "agent" in options or (options.get("promptMode") == "replace" and hctx.system is not None):
                command.extend(["--agent", agent])
            if model is not None or expected_modalities:
                command.extend(["--model", f"{provider_id}/{model_id}"])
            if model is not None and model.effort:
                command.extend(["--variant", model.effort])
            malformed_event = False

            def receive(line):
                nonlocal malformed_event
                if not line.strip():
                    return
                try:
                    hctx.readEvent(line)
                except (ValueError, TypeError):
                    malformed_event = True

            for part in current_files:
                command.extend(["-f", part["path"]])
            stdin = hctx.message[-1]["text"] if current_files else hctx.message or ""
            run = execution.execute(command, stdin=stdin, env=env, on_stdout=receive)
            cancelled = run.status is Status.CANCELLED or execution.cancellationRequested()
            failed = malformed_event or hctx.event_error or run.status not in (Status.SUCCEEDED, Status.CANCELLED)
            cleanup = {"cleanup": True} if cancelled else {}
            exported = execution.execute([program, "export", hctx.session_id], timeout=30, env=env, **cleanup)
            cancelled = cancelled or exported.status is Status.CANCELLED or execution.cancellationRequested()
            if exported.status is not Status.SUCCEEDED:
                if cancelled and not failed:
                    return Status.CANCELLED
                return Status.TIMEOUT if not failed and exported.status is Status.TIMEOUT else Status.FAILED
            try:
                hctx.readExport(Json.loads(exported.stdout))
            except (ValueError, TypeError):
                return Status.FAILED

            # The imported messages are reference evidence, outside the supplied span.
            prefix_size = len(hctx.message_turn_ids)
            messages = hctx.document["messages"][prefix_size:]
            hctx.document = {"info": hctx.document["info"], "messages": messages,
                             "prefix": hctx.document["messages"][:prefix_size]}
            read_status = None
            for item in messages:
                if not isinstance(item, dict) or not isinstance(info := item.get("info"), dict):
                    continue
                if info.get("role") != "assistant" or not isinstance(parts := item.get("parts"), list):
                    continue
                identity = (info.get("providerID"), info.get("modelID"))
                inputs = catalog.get(identity, {}) if all(isinstance(key, str) for key in identity) else {}
                for part in parts:
                    if not isinstance(part, dict) or not isinstance(state := part.get("state"), dict):
                        continue
                    attachments = state.get("attachments")
                    if not isinstance(attachments, list):
                        continue
                    for file in attachments:
                        mime = file.get("mime") if isinstance(file, dict) else None
                        modality = media_types.get(mime) if isinstance(mime, str) else None
                        if modality is not None:
                            expected_modalities.setdefault(modality)
                        if read_status is None:
                            allowed = inputs.get(modality)
                            if modality is None or type(allowed) is not bool:
                                read_status = Status.UNSUPPORTED
                            elif not allowed:
                                read_status = unsupported[modality]
            terminal = finalStatus(messages, expected_modalities)
            explicit_rejection = terminal is not None and terminal.base() is Status.UNSUPPORTED
            failed = malformed_event or (failed and not explicit_rejection) or terminal is Status.FAILED or (
                terminal is Status.CANCELLED and not cancelled)
            if terminal is Status.SUCCEEDED and read_status is not None:
                terminal = read_status
            try:
                emit(hctx)
            except (ValueError, TypeError):
                terminal = Status.FAILED
            except EOFError:
                terminal = Status.CANCELLED if cancelled else Status.FAILED
            except NotImplementedError as error:
                if cancelled:
                    terminal = Status.CANCELLED
                elif not explicit_rejection:
                    terminal = error.args[0] if error.args and isinstance(error.args[0], Status) else Status.UNSUPPORTED
            recoverChildren(messages, cleanup)
            if failed:
                return Status.FAILED
            if terminal is not None and terminal.base() in (Status.FAILED, Status.UNSUPPORTED):
                return terminal
            if cancelled or execution.cancellationRequested():
                return Status.CANCELLED
            return terminal if terminal is not None else Status.FAILED
        finally:
            if run_dir is not None:
                try:
                    shutil.rmtree(run_dir)
                except OSError as error:
                    try:
                        warnings.warn(f"Failed to remove OpenCode run directory: {error}", ResourceWarning)
                    except Warning:
                        pass

class OpenCodeHarnessFactory(HarnessFactory):
    """Create the OpenCode product family."""

    name = "opencode"
    VERSION_PATTERN = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

    @classmethod
    def setCfgBuilderOptions(cls, cfg_builder, default: bool = False) -> None:
        options = {} if "npmOffline" in cfg_builder.harness.options() else {"npmOffline": True}
        if not default:
            if options:
                cfg_builder.harness.options(options)
            return

        def mergeConfig(target, source):
            for key, value in source.items():
                current = target.get(key)
                if isinstance(current, dict) and isinstance(value, dict):
                    mergeConfig(current, value)
                else:
                    target[key] = value

        xdg = os.environ.get("XDG_CONFIG_HOME")
        directory = (Path(xdg) if xdg else Path.home() / ".config") / "opencode"
        paths = [directory / name for name in ("config.json", "opencode.json", "opencode.jsonc")]
        paths = [path for path in paths if path.exists()]
        explicit = os.environ.get("OPENCODE_CONFIG")
        if explicit is not None:
            if not explicit.strip():
                raise ValueError("OpenCode explicit configuration path is invalid")
            paths.append(Path(explicit))

        document = {}
        for path in paths:
            try:
                if not path.is_file():
                    raise ValueError("not a regular file")
                source = Json.loads(path.read_text(encoding="utf-8"), jsonc=True)
                if not isinstance(source, dict):
                    raise ValueError("not an object")
                # OpenCode decodes a scalar permission as a wildcard rule
                # before merging. Keep the scalar form when no object is involved.
                earlier, later = document.get("permission"), source.get("permission")
                if isinstance(earlier, dict) and later in ("allow", "ask", "deny"):
                    source["permission"] = {"*": later}
                elif isinstance(later, dict) and earlier in ("allow", "ask", "deny"):
                    document["permission"] = {"*": earlier}
                mergeConfig(document, source)
            except (OSError, UnicodeError, ValueError):
                raise ValueError("OpenCode configuration is not a readable valid JSON object") from None
        agent = document.get("default_agent", document.get("agent"))
        if isinstance(agent, str) and agent.strip():
            options["agent"] = agent
        agents = document.get("agent")
        selected_agent = agents.get(options.get("agent", "build")) if isinstance(agents, dict) else None
        try:
            permissions = document.get("permission", "allow")
            if isinstance(selected_agent, dict) and "permission" in selected_agent:
                agent_permissions = selected_agent["permission"]
                if permissions in ("allow", "ask", "deny"):
                    permissions = {"*": permissions}
                if agent_permissions in ("allow", "ask", "deny"):
                    agent_permissions = {"*": agent_permissions}
                if not isinstance(permissions, dict) or not isinstance(agent_permissions, dict):
                    raise ValueError("Invalid non-interactive permission")
                # Agent rules follow global rules. Move overridden keys to their later position.
                for tool, rule in agent_permissions.items():
                    earlier = permissions.pop(tool, None)
                    if isinstance(rule, dict):
                        if earlier in ("allow", "ask", "deny"):
                            earlier = {"*": earlier}
                        if isinstance(earlier, dict):
                            earlier = {key: action for key, action in earlier.items() if key not in rule}
                            mergeConfig(earlier, rule)
                            rule = earlier
                    permissions[tool] = rule
            permissions = cls.resolvePermissions(permissions, allow_ask=True)
        except ValueError:
            warnings.warn("Invalid OpenCode permission; permissions default to deny", stacklevel=2)
            permissions = "deny"
        if isinstance(permissions, str):
            permissions = {"*": permissions}
        permissions.pop("question", None)
        permissions["question"] = "deny"
        options["permissions"] = permissions
        model = document.get("model")
        selected = None
        if model is not None:
            if cfg_builder.env.mode() == "sandbox":
                warnings.warn(
                    "OpenCode model discovery is skipped during sandbox configuration",
                    stacklevel=2,
                )
            else:
                variant = document.get("variant")
                if isinstance(model, str) and "/" in model and (variant is None or isinstance(variant, str)):
                    provider, name = model.split("/", 1)
                    try:
                        selected = next((item for item in cls.getProvidedModelList()
                                         if item.provider == provider and item.name == name), None)
                        if selected is not None and variant is not None:
                            selected = selected.selectEffort(variant)
                    except (ValueError, TypeError, RuntimeError, OSError):
                        selected = None
                if selected is None:
                    warnings.warn("OpenCode default model or variant could not be matched", stacklevel=2)
        cfg_builder.harness.options(options)
        cfg_builder.provider.provider(None).provider.model(selected)

    @classmethod
    def resolvePermissions(cls, value, *, allow_ask=False, default_deny=False):
        if isinstance(value, Mapping):
            if any(not isinstance(key, str) or not key for key in value):
                raise ValueError("Invalid non-interactive permission key")
            for key, rule in value.items():
                if isinstance(rule, Mapping) and (
                    key in {"todowrite", "question", "webfetch", "websearch", "doom_loop"}
                    or any(isinstance(action, Mapping) for action in rule.values())
                ):
                    raise ValueError("Invalid non-interactive permission rule")
            result = {"*": "deny"} if default_deny and "*" not in value else {}
            result.update({
                key: cls.resolvePermissions(item, allow_ask=allow_ask, default_deny=default_deny)
                for key, item in value.items()
            })
            return result
        if allow_ask and value == "ask":
            return "allow"
        if isinstance(value, str) and value in ("allow", "deny"):
            return value
        raise ValueError("Invalid non-interactive permission")

    @staticmethod
    def executable(env_vals):
        found = shutil.which("opencode", path=env_vals.get("PATH", ""))
        if found is None:
            return None
        path = Path(found)
        return path if path.is_file() and os.access(path, os.X_OK) else None

    @classmethod
    def canCfgBuilderWorks(cls, builder):
        """Require an executable OpenCode on PATH and valid static configuration.

        Host mode verifies OpenCode >= 1.19.4 with a bounded probe during
        validation. Sandbox mode defers that probe to each Harness run, where
        it executes through the configured Execution boundary.

        An external provider requires a selected model with matching provider
        and API format; otherwise OpenCode may use its native configuration.
        Options are npmOffline (boolean), agent (nonempty text), promptMode (append or replace), and
        permissions (allow/deny or recursively nested native objects).
        With an explicit provider, selected efforts must be one of none,
        minimal, low, medium, high, xhigh or max so the overlay can rebuild them as
        reasoningEffort. Without an external provider, OpenCode resolves the selected
        effort from its native catalog and receives it through --variant.
        Environment PATH selects the executable; OPENCODE_CONFIG and
        OPENCODE_DB identify explicit native resources.
        """
        options = builder.harness.options()
        provided = ["harness.options"] if options else []
        invalid = []
        if set(options) - {"agent", "promptMode", "permissions", "npmOffline"}:
            invalid.append("harness.options")
        if type(options.get("npmOffline")) is not bool:
            invalid.append("harness.options.npmOffline")
        if "agent" in options and (not isinstance(options["agent"], str) or not options["agent"].strip()):
            invalid.append("harness.options.agent")
        if "promptMode" in options and options["promptMode"] not in ("append", "replace"):
            invalid.append("harness.options.promptMode")
        if "permissions" in options:
            try:
                cls.resolvePermissions(options["permissions"])
            except ValueError:
                invalid.append("harness.options.permissions")
        provider = builder.provider.provider()
        model = builder.provider.model()
        if provider is not None:
            provided.append("provider.provider")
        if model is not None:
            provided.append("model")
        if provider is not None and model is None:
            invalid.append("model")
        elif provider is not None and (model.provider != provider.name or model.api_format != provider.api_format):
            invalid.extend(("model.provider", "model.api_format"))
        if model is not None and model.effort is not None and provider is not None:
            if model.effort not in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}:
                invalid.append("model.effort")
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
                    if probe.returncode:
                        invalid.append(f"opencode version (probe exited with code {probe.returncode})")
                    elif match is None:
                        invalid.append("opencode version (unrecognized output; requires >= 1.19.4)")
                    elif tuple(map(int, match.groups())) < (1, 19, 4):
                        detected = ".".join(match.groups())
                        invalid.append(f"opencode version (incompatible version {detected}; requires >= 1.19.4)")
                    else:
                        provided.append("opencode version")
                except subprocess.TimeoutExpired:
                    invalid.append("opencode version (probe timed out after 10 seconds)")
                except (OSError, subprocess.SubprocessError):
                    invalid.append("opencode version (probe execution failed)")
        if invalid:
            raise ValueError(f"OpenCode configuration: provided fields {sorted(provided)}; missing or invalid fields {sorted(set(invalid))}")

    @classmethod
    def getProvidedModelList(cls):
        env_vals = dict(os.environ)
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
            provider, separator, name = text[index:newline].strip().partition("/")
            if not separator or not provider or not name or (provider, name) in seen:
                raise ValueError("Invalid or duplicate OpenCode model identity")
            seen.add((provider, name))
            index = newline + 1
            while index < len(text) and text[index].isspace():
                index += 1
            try:
                value, index = Json.decode(text, index)
            except ValueError:
                raise ValueError("Invalid OpenCode model listing metadata") from None
            if not isinstance(value, dict) or value.get("providerID") != provider or value.get("id") != name:
                raise ValueError("Invalid OpenCode model metadata")
            api = value.get("api")
            if not isinstance(api, dict) or not isinstance(api.get("npm"), str) or not api["npm"]:
                raise ValueError("Invalid OpenCode model metadata")
            npm = api["npm"]
            if npm == "@ai-sdk/openai":
                api_format = ApiFormat.OPENAI
            elif npm == "@ai-sdk/openai-compatible":
                api_format = ApiFormat.OPENAI_COMPATIBLE
            else:
                continue
            limits, variants = value.get("limit"), value.get("variants", {})
            if not isinstance(limits, dict) or not isinstance(variants, dict):
                raise ValueError("Invalid OpenCode model metadata")
            if any(type(limits.get(key)) is not int or limits[key] <= 0 for key in ("context", "output")) or any(not key or not isinstance(item, dict) for key, item in variants.items()):
                raise ValueError("Invalid OpenCode model limits or variants")
            models.append(ModelSpec(provider, api_format, name, tuple(variants), None, limits["context"], limits["output"]))
        return tuple(models)

    @classmethod
    def getHarnessOptions(cls):
        return {"permissions": {"bash": "allow"}}

    @classmethod
    def canExecuteCommands(cls, builder) -> bool:
        try:
            permissions = cls.resolvePermissions(
                builder.harness.options().get("permissions", "deny"), default_deny=True,
            )
        except ValueError:
            return False
        if isinstance(permissions, Mapping):
            # OpenCode uses the last matching rule. Tool patterns support * and ?, not character classes.
            for tool, rule in reversed(permissions.items()):
                pattern = tool.removesuffix(" *").replace("[", "[[]")
                if os.name == "nt":
                    pattern = pattern.lower()
                if fnmatchcase("bash", pattern):
                    return rule == "allow"
            return False
        return permissions == "allow"

    @classmethod
    def getRequiredPaths(cls, env_vals, home_cache):
        found = cls.executable(env_vals)
        if found is None:
            raise FileNotFoundError("OpenCode executable is unavailable")
        paths = [(path, False) for path in cls.getPosixRuntimePaths(found)]
        if env_vals.get("OPENCODE_CONFIG"):
            path = Path(env_vals["OPENCODE_CONFIG"])
            if not path.is_file():
                raise ValueError("OPENCODE_CONFIG must identify a regular file")
            paths.extend(((path, False), (path.resolve(), False)))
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
            paths.append((parent, True))
        return tuple(dict.fromkeys(paths))

    @classmethod
    def getOwnedPaths(cls, env_vals, home_cache):
        root = Path(home_cache).absolute() / "opencode"
        cache = root / f"agent-{uuid4().hex}"
        while cache.exists() or cache.is_symlink():
            cache = root / f"agent-{uuid4().hex}"
        return (cache,)

    @classmethod
    def getHarness(cls, config):
        return OpenCodeHarness(config, OpenCodeSerializer())
