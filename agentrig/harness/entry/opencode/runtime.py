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

from ...base import Harness, HarnessFactory
from ....utils.config import ApiFormat, ModelSpec
from ....utils.misc import Json, Status
from .serializer import OpenCodeContext, OpenCodeSerializer


class OpenCodeHarness(Harness):
    """Import a fresh session, run it, and export the resulting history."""

    def run(self, execution, hctx, emit) -> Status:
        media_types = {"image/png": "image", "image/jpeg": "image", "image/webp": "image", "application/pdf": "pdf"}
        unsupported = {"image": Status.UNSUPPORTED_IMAGE, "pdf": Status.UNSUPPORTED_PDF}
        api_format = (
            self.cfg.provider.model.api_format
            if self.cfg.provider.model is not None else ApiFormat.OPENAI_COMPATIBLE
        )

        def isContextOverflowError(error) -> bool:
            if not isinstance(error, dict):
                return False
            if error.get("name") == "ContextOverflowError":
                return True
            if error.get("name") != "APIError":
                return False
            data = error.get("data")
            if not isinstance(data, dict):
                return False
            raw_body = data.get("responseBody")
            if isinstance(raw_body, str):
                try:
                    parsed = Json.loads(raw_body)
                except ValueError:
                    parsed = None
            elif isinstance(raw_body, dict):
                parsed = raw_body
            else:
                parsed = None
            err_obj = parsed.get("error") if isinstance(parsed, dict) else None
            if isinstance(err_obj, dict) and api_format.isContextOverflow(err_obj.get("code"), err_obj.get("message")):
                return True
            return api_format.isContextOverflow(message=data.get("message"))

        def finalStatus(messages, modalities):
            assistants = [item["info"] for item in messages if isinstance(item, dict)
                          and isinstance(item.get("info"), dict) and item["info"].get("role") == "assistant"]
            errors = [info["error"] for info in assistants if info.get("error") is not None]
            if errors:
                first_error = errors[0]
                if isinstance(first_error, dict):
                    err_name = first_error.get("name") or "Error"
                    err_data = first_error.get("data")
                    err_msg = err_data.get("message") if isinstance(err_data, dict) else None
                    err_desc = f"stage=final; {err_name}: {err_msg}" if err_msg else f"stage=final; {err_name}"
                else:
                    err_desc = f"stage=final; {first_error}"
                if all(isinstance(error, dict) and error.get("name") == "MessageAbortedError" for error in errors):
                    return Status.CANCELLED(err_desc)
                if all(isContextOverflowError(error) for error in errors):
                    return Status.FAILED_CONTEXT_OVERFLOW(err_desc)
                codes = []
                for error in errors:
                    if not isinstance(error, dict) or error.get("name") != "APIError":
                        return Status.FAILED(err_desc)
                    try:
                        codes.append(Json.loads(error["data"]["responseBody"])["error"]["code"])
                    except (KeyError, TypeError, ValueError):
                        return Status.FAILED(err_desc)
                for modality in modalities:
                    if all(code in (f"unsupported_{modality}", f"{modality}_not_supported") for code in codes):
                        return unsupported[modality](f"{err_desc}; code={codes[0]}")
                return Status.FAILED(f"{err_desc}; code={codes[0]}" if codes else err_desc)
            final = messages[-1].get("info") if messages and isinstance(messages[-1], dict) else None
            if not isinstance(final, dict):
                return None
            return Status.SUCCEEDED if (final.get("role") == "assistant" and final.get("summary") is not True
                                        and final.get("finish") == "stop") else None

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
                        if response.status.base() == Status.CANCELLED:
                            return
                        if response.status != Status.SUCCEEDED:
                            continue
                        try:
                            document = Json.loads(response.stdout)
                            if (not isinstance(document, dict) or not isinstance(header := document.get("info"), dict)
                                    or header.get("id") != child or header.get("parentID") != parent
                                    or not isinstance(child_messages := document.get("messages"), list)):
                                continue
                            child_document = {"info": header, "messages": child_messages, **(
                                {"persist": document["persist"]} if "persist" in document else {})}
                            fragment = OpenCodeContext(child_document, None, None, hctx.workspace)
                        except (ValueError, TypeError):
                            continue
                        try:
                            emit(fragment, session_id=child)
                        except (EOFError, NotImplementedError, ValueError, TypeError):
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
                for file in (part,) if part["type"] == "file" else part.get("state", {}).get("attachments", ()):
                    expected_modalities.setdefault(media_types[file["mime"]])
        for file in current_files:
            expected_modalities.setdefault(media_types[file["mime"]])
        if self.cfg.env.mode == "sandbox":
            roots = [hctx.workspace, *(path for path, _ in self.cfg.env.paths)]
            if any(not any(Path(file["path"]).is_relative_to(root.resolve()) for root in roots) for file in current_files):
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
                    limit = {key: value for key, value in (
                        ("context", item.context_window), ("output", item.max_tokens)) if value is not None}
                    entry = {"name": item.name, **({"limit": limit} if limit else {})}
                    efforts = [effort for effort in item.efforts
                               if effort in {"none", "minimal", "low", "medium", "high", "xhigh", "max"}]
                    if efforts:
                        entry["variants"] = {effort: {"reasoningEffort": effort} for effort in efforts}
                    projected[item.name] = entry
                provider_options = {"baseURL": provider.gateway, "apiKey": provider.api_key, **(
                    {"headers": dict(provider.headers)} if provider.headers else {})}
                native = overlay.setdefault("provider", {}).setdefault(model.provider, {})
                native.update({
                    "npm": "@ai-sdk/openai" if model.api_format == ApiFormat.OPENAI else "@ai-sdk/openai-compatible",
                    "options": provider_options,
                })
            # Project the frozen policy in rule order. OpenCode uses the last match.
            permissions = OpenCodeHarnessFactory.resolvePermissions(
                options.get("permissions", "deny"), default_deny=True)
            if isinstance(permissions, str):
                permissions = {"*": permissions}
            if self.cfg.harness.allow_commands is not None:
                permissions.pop("bash", None)
                permissions["bash"] = "allow" if self.cfg.harness.allow_commands else "deny"
            if self.cfg.harness.allow_web is not None:
                web_action = "allow" if self.cfg.harness.allow_web else "deny"
                permissions.pop("webfetch", None)
                permissions.pop("websearch", None)
                permissions["webfetch"] = web_action
                permissions["websearch"] = web_action
            if self.cfg.harness.allow_subagents is not None:
                permissions.pop("task", None)
                permissions["task"] = "allow" if self.cfg.harness.allow_subagents else "deny"
            permissions.pop("question", None)
            permissions["question"] = "deny"
            overlay["permission"] = permissions
            compaction = overlay.setdefault("compaction", {})
            compaction["prune"] = False if self.cfg.harness.auto_prune is None else self.cfg.harness.auto_prune
            if self.cfg.harness.auto_compact is not None:
                compaction["auto"] = self.cfg.harness.auto_compact
            overlay.setdefault("agent", {}).setdefault(agent, {})["permission"] = deepcopy(permissions)
            if options.get("promptMode") == "replace" and hctx.system is not None:
                overlay.setdefault("agent", {}).setdefault(agent, {}).update(
                    {"mode": "primary", "prompt": hctx.system},
                )
        except (ValueError, TypeError, AttributeError):
            return Status.FAILED
        private_cache = self.cfg.env.mode == "sandbox"
        cache = self.cfg.env.owned_paths[0] if private_cache else (self.cfg.env.home_cache / "opencode").absolute()
        run_dir = None
        try:
            if not private_cache:
                if any(path.is_symlink() for path in (cache, *cache.parents)):
                    return Status.FAILED
                cache.mkdir(parents=True, exist_ok=True, mode=0o700)
            if (any(path.is_symlink() for path in (cache, *cache.parents)) or not cache.is_dir()
                    or private_cache and any(cache.iterdir())):
                return Status.FAILED
            run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=cache))
            env = {"OPENCODE_DISABLE_PRUNE": "1", "npm_config_offline": str(options["npmOffline"]).lower(),
                   "OPENCODE_DB": str(run_dir / "session.db")}
            for key, name in (("HOME", "home"), ("XDG_CONFIG_HOME", "config"),
                              ("XDG_DATA_HOME", "data"), ("XDG_CACHE_HOME", "cache"),
                              ("XDG_STATE_HOME", "state"), ("TMPDIR", "tmp")):
                directory = run_dir / name
                directory.mkdir(mode=0o700)
                env[key] = str(directory)
            # --auto handles residual asks. Keep denies and following exceptions at session priority.
            rules = []
            home = env.get("HOME", environment.get("HOME")) if os.name != "nt" else environment.get("USERPROFILE")
            for tool, rule in permissions.items():
                for pattern, action in ({"*": rule} if isinstance(rule, str) else rule).items():
                    if not rules and action == "allow":
                        continue
                    prefix = "~" if pattern in ("~", "~/" ) or pattern.startswith("~/") else "$HOME" if pattern.startswith("$HOME") else ""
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
            match = (OpenCodeHarnessFactory.VERSION_PATTERN.fullmatch((probe.stdout or probe.stderr).strip())
                     if probe.status == Status.SUCCEEDED else None)
            if probe.status in (Status.CANCELLED, Status.TIMEOUT):
                return probe.status
            if match is None or tuple(map(int, match.groups())) < (1, 19, 4):
                detail = probe.error or probe.stderr.strip() or probe.stdout.strip() or "invalid version output"
                return Status.FAILED(f"stage=probe; returncode={probe.returncode}; {detail}")
            catalog, catalog_checked = {}, False

            def ensureCatalog():
                nonlocal catalog_checked
                if catalog_checked:
                    return None
                catalog_checked = True
                listing = execution.execute([program, "models", "--verbose"], timeout=30, env=env)
                if listing.status != Status.SUCCEEDED:
                    return listing.status
                try:
                    for provider, name, item in OpenCodeHarnessFactory.parseModelListing(listing.stdout):
                        inputs = item["capabilities"]["input"]
                        if not isinstance(inputs, dict):
                            return Status.FAILED
                        catalog[(provider, name)] = inputs
                except (KeyError, TypeError, ValueError):
                    return Status.FAILED
                return None

            if expected_modalities and (error := ensureCatalog()) is not None:
                return error
            injected = set()
            if projected:
                explicit_models = native.setdefault("models", {})
                if not isinstance(explicit_models, dict):
                    return Status.FAILED
                for name, entry in projected.items():
                    explicit = explicit_models.get(name, {})
                    if not isinstance(explicit, dict):
                        return Status.FAILED
                    if "modalities" not in explicit and (not expected_modalities or (provider_id, name) not in catalog):
                        entry["modalities"] = {"input": ["text", "image", "pdf"], "output": ["text"]}
                        injected.add((provider_id, name))
                        if expected_modalities:
                            catalog[(provider_id, name)] = {"image": True, "pdf": True}
                    explicit_models[name] = {**explicit, **entry}
                env["OPENCODE_CONFIG_CONTENT"] = json.dumps(overlay, ensure_ascii=False)
            if expected_modalities:
                if model is None:
                    config = execution.execute([program, "debug", "config"], timeout=30, env=env)
                    if config.status != Status.SUCCEEDED:
                        return config.status
                    try:
                        effective = Json.loads(config.stdout)
                        selected = effective.get("agent", {}).get(
                            options.get("agent", effective.get("default_agent", agent)), {})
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
            if (imported.status != Status.SUCCEEDED
                    or imported.stdout.strip() != f"Imported session: {hctx.session_id}"):
                detail = imported.error or imported.stderr.strip() or imported.stdout.strip() or "unexpected import output"
                return Status.FAILED(f"stage=import; returncode={imported.returncode}; {detail}")
            command = [program, "run", "--format", "json", "--thinking", "--auto", "--dir",
                       str(hctx.workspace), "--session", hctx.session_id]
            if "agent" in options or (options.get("promptMode") == "replace" and hctx.system is not None):
                command.extend(["--agent", agent])
            if model is not None or expected_modalities:
                command.extend(["--model", f"{provider_id}/{model_id}"])
            if model is not None and model.effort:
                command.extend(["--variant", model.effort])
            malformed_event = False
            event_error_desc = None
            live_emitted = {}
            confirmed_messages = set()

            def emitPart(key, part):
                fragment = OpenCodeContext(
                    {"info": {"id": hctx.session_id}}, None, None, hctx.workspace, message_turn_ids={},
                )
                fragment.observed_parts[key] = part
                emit(fragment)
                emitted_ids = fragment.message_turn_ids.get(key[0])
                if emitted_ids:
                    live_emitted[key] = emitted_ids[0]

            def receive(line):
                nonlocal malformed_event, event_error_desc
                if not line.strip(): return
                try:
                    hctx.readEvent(line)
                except (ValueError, TypeError) as exc:
                    malformed_event = True
                    if event_error_desc is None:
                        event_error_desc = f"stage=event; {type(exc).__name__}: {exc}"
                    return
                for key, part in hctx.observed_parts.items():
                    if isinstance(part, dict) and part.get("type") == "tool":
                        confirmed_messages.add(key[0])
                for key, part in hctx.observed_parts.items():
                    if key in live_emitted or key[0] not in confirmed_messages:
                        continue
                    emitPart(key, part)

            for part in current_files:
                command.extend(["-f", part["path"]])
            stdin = hctx.message[-1]["text"] if current_files else hctx.message or ""
            run = execution.execute(command, stdin=stdin, env=env, on_stdout=receive)
            cancelled = run.status == Status.CANCELLED or execution.cancellationRequested()
            verify_failed = malformed_event
            verify_error_desc = event_error_desc
            failed = malformed_event or hctx.event_error or run.status not in (Status.SUCCEEDED, Status.CANCELLED)
            run_error_desc = (
                event_error_desc
                or ("stage=event; event error reported" if hctx.event_error else None)
                or (f"stage=run; returncode={run.returncode}; {run.error or run.stderr.strip() or 'opencode run failed'}"
                    if run.status not in (Status.SUCCEEDED, Status.CANCELLED) else None)
            )
            cleanup = {"cleanup": True} if cancelled else {}
            exported = execution.execute([program, "export", hctx.session_id], timeout=30, env=env, **cleanup)
            cancelled = cancelled or exported.status == Status.CANCELLED or execution.cancellationRequested()
            if exported.status != Status.SUCCEEDED:
                if cancelled and not failed:
                    return Status.CANCELLED
                if not failed and exported.status == Status.TIMEOUT:
                    return Status.TIMEOUT
                if failed and not malformed_event and exported.status == Status.CANCELLED:
                    return Status.FAILED(run_error_desc) if run_error_desc else Status.FAILED
                detail = exported.error or exported.stderr.strip() or "opencode export failed"
                return Status.FAILED_CONTEXT_VERIFY(f"stage=export; returncode={exported.returncode}; {detail}")
            try:
                hctx.readExport(Json.loads(exported.stdout))
            except (ValueError, TypeError) as exc:
                return Status.FAILED_CONTEXT_VERIFY(f"stage=read_export; {type(exc).__name__}: {exc}")

            # The imported messages are reference evidence, outside the supplied span.
            prefix_size = len(hctx.message_turn_ids)
            messages = hctx.document["messages"][prefix_size:]
            hctx.document = {"info": hctx.document["info"], "messages": messages,
                             "prefix": hctx.document["messages"][:prefix_size],
                             **({"emitted_parts": live_emitted} if live_emitted else {})}
            read_status = None
            for item in messages:
                if not isinstance(item, dict) or not isinstance(info := item.get("info"), dict):
                    continue
                if info.get("role") != "assistant" or not isinstance(parts := item.get("parts"), list):
                    continue
                if not hctx.recordTokenUsage(info.get("tokens")):
                    for part in parts:
                        if isinstance(part, dict) and part.get("type") == "step-finish":
                            hctx.recordTokenUsage(part.get("tokens"))
                identity = (info.get("providerID"), info.get("modelID"))
                for part in parts:
                    state = part.get("state") if isinstance(part, dict) else None
                    attachments = state.get("attachments") if isinstance(state, dict) else None
                    if not isinstance(attachments, list):
                        continue
                    for file in attachments:
                        mime = file.get("mime") if isinstance(file, dict) else None
                        modality = media_types.get(mime) if isinstance(mime, str) else None
                        if modality is not None:
                            expected_modalities.setdefault(modality)
                        if read_status is not None:
                            continue
                        if modality is None:
                            read_status = Status.UNSUPPORTED
                        elif identity in injected:
                            continue
                        else:
                            inputs = {}
                            if all(isinstance(key, str) for key in identity):
                                if not catalog_checked and (error := ensureCatalog()) is not None:
                                    read_status = error
                                    continue
                                inputs = catalog.get(identity, {})
                            allowed = inputs.get(modality)
                            if type(allowed) is not bool:
                                read_status = Status.UNSUPPORTED
                            elif not allowed:
                                read_status = unsupported[modality]
            terminal = finalStatus(messages, expected_modalities)
            explicit_overflow = terminal == Status.FAILED_CONTEXT_OVERFLOW
            explicit_rejection = terminal is not None and terminal.base() == Status.UNSUPPORTED
            failed = (malformed_event
                      or (failed and not explicit_rejection and not explicit_overflow)
                      or terminal == Status.FAILED
                      or (terminal == Status.CANCELLED and not cancelled))
            if terminal == Status.SUCCEEDED and read_status is not None:
                terminal = read_status
            try:
                emit(hctx)
            except (ValueError, TypeError) as exc:
                verify_failed = True
                verify_error_desc = f"stage=deserialize; {type(exc).__name__}: {exc}"
                terminal = Status.FAILED_CONTEXT_VERIFY(verify_error_desc)
            except EOFError as exc:
                terminal = Status.CANCELLED if cancelled else Status.FAILED(f"stage=deserialize; EOFError: {exc}")
            except NotImplementedError as error:
                if cancelled:
                    terminal = Status.CANCELLED
                elif not explicit_rejection:
                    reason = " ".join(str(error).split())
                    base = error.args[0] if error.args and isinstance(error.args[0], Status) else Status.UNSUPPORTED
                    terminal = base if base.desc is not None else base(
                        f"stage=deserialize; {reason}" if reason else "stage=deserialize; unsupported"
                    )
            recoverChildren(messages, cleanup)
            if verify_failed and not explicit_overflow and not explicit_rejection:
                return Status.FAILED_CONTEXT_VERIFY(verify_error_desc or "stage=verify; context verification failed")
            if failed:
                if terminal is not None and terminal.desc is not None and terminal == Status.FAILED:
                    return terminal
                return Status.FAILED(run_error_desc) if run_error_desc else Status.FAILED
            if terminal is not None and terminal.base() in (Status.FAILED, Status.UNSUPPORTED):
                return terminal
            if cancelled or execution.cancellationRequested():
                return Status.CANCELLED
            return terminal if terminal is not None else Status.FAILED("stage=final; session did not reach a stop finish")
        finally:
            if run_dir is not None:
                shutil.rmtree(run_dir)

class OpenCodeHarnessFactory(HarnessFactory):
    """Create the OpenCode product family."""

    name = "opencode"
    VERSION_PATTERN = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

    @classmethod
    def setCfgBuilderOptions(cls, cfg_builder, default: bool = False) -> None:
        if cfg_builder.harness.auto_prune() is None:
            cfg_builder.harness.auto_prune(False)
        options = {} if "npmOffline" in cfg_builder.harness.options() else {"npmOffline": True}
        if not default:
            if options:
                cfg_builder.harness.options(options)
            return

        def mergeConfig(target, source):
            for key, value in source.items():
                if isinstance(target.get(key), dict) and isinstance(value, dict):
                    mergeConfig(target[key], value)
                else:
                    target[key] = value

        xdg = os.environ.get("XDG_CONFIG_HOME")
        directory = (Path(xdg) if xdg else Path.home() / ".config") / "opencode"
        paths = [path for name in ("config.json", "opencode.json", "opencode.jsonc")
                 if (path := directory / name).exists()]
        if (explicit := os.environ.get("OPENCODE_CONFIG")) is not None:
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
                # OpenCode decodes a scalar permission as a wildcard rule before merging.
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
                permissions = {"*": permissions} if permissions in ("allow", "ask", "deny") else permissions
                agent_permissions = ({"*": agent_permissions} if agent_permissions in ("allow", "ask", "deny")
                                     else agent_permissions)
                if not isinstance(permissions, dict) or not isinstance(agent_permissions, dict):
                    raise ValueError("Invalid non-interactive permission")
                # Agent rules follow global rules. Move overridden keys to their later position.
                for tool, rule in agent_permissions.items():
                    earlier = permissions.pop(tool, None)
                    if isinstance(rule, dict):
                        earlier = {"*": earlier} if earlier in ("allow", "ask", "deny") else earlier
                        if isinstance(earlier, dict):
                            combined = {k: a for k, a in earlier.items() if k not in rule}
                            mergeConfig(combined, rule)
                            rule = combined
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
                warnings.warn("OpenCode model discovery is skipped during sandbox configuration", stacklevel=2)
            else:
                variant = document.get("variant")
                if isinstance(model, str) and "/" in model and (variant is None or isinstance(variant, str)):
                    provider, name = model.split("/", 1)
                    try:
                        selected = next((item.selectEffort(variant) if variant is not None else item
                                         for item in cls.getProvidedModelList()
                                         if item.provider == provider and item.name == name), None)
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
                if isinstance(rule, Mapping) and (key in {"todowrite", "question", "webfetch", "websearch", "doom_loop"}
                                                  or any(isinstance(action, Mapping) for action in rule.values())):
                    raise ValueError("Invalid non-interactive permission rule")
            result = {"*": "deny"} if default_deny and "*" not in value else {}
            result.update({key: cls.resolvePermissions(item, allow_ask=allow_ask, default_deny=default_deny)
                           for key, item in value.items()})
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

        Host mode verifies OpenCode >= 1.19.4 with a bounded probe during validation. Sandbox mode defers
        that probe to each Harness run, where it executes through the configured Execution boundary. An
        external provider requires a selected model with matching provider and API format; otherwise
        OpenCode may use its native configuration. Options are npmOffline (boolean), agent (nonempty text),
        promptMode (append or replace), and permissions (allow/deny or recursively nested native objects).
        With an explicit provider, selected efforts must be one of none, minimal, low, medium, high, xhigh
        or max so the overlay can rebuild them as reasoningEffort. Without an external provider, OpenCode
        resolves the selected effort from its native catalog and receives it through --variant. Environment
        PATH selects the executable; OPENCODE_CONFIG and OPENCODE_DB identify explicit native resources.
        """
        options = builder.harness.options()
        provided = ["harness.options"] if options else []
        invalid = []
        if set(options) - {"agent", "promptMode", "permissions", "npmOffline"}: invalid.append("harness.options")
        if type(options.get("npmOffline")) is not bool: invalid.append("harness.options.npmOffline")
        if "agent" in options and (not isinstance(options["agent"], str) or not options["agent"].strip()):
            invalid.append("harness.options.agent")
        if "promptMode" in options and options["promptMode"] not in ("append", "replace"):
            invalid.append("harness.options.promptMode")
        if builder.harness.auto_prune() is True:
            invalid.append("harness.auto_prune")
        if "permissions" in options:
            try:
                resolved_permissions = cls.resolvePermissions(options["permissions"])
            except ValueError:
                invalid.append("harness.options.permissions")
            else:
                for field_name, desired, tool_names in (
                    ("allow_commands", builder.harness.allow_commands(), ("bash",)),
                    ("allow_web", builder.harness.allow_web(), ("webfetch", "websearch")),
                    ("allow_subagents", builder.harness.allow_subagents(), ("task",)),
                ):
                    if desired is None:
                        continue
                    expected_action = "allow" if desired else "deny"
                    if isinstance(resolved_permissions, Mapping):
                        for tool_name in tool_names:
                            explicit = resolved_permissions.get(tool_name)
                            if explicit is None:
                                continue
                            if isinstance(explicit, str) and explicit != expected_action:
                                invalid.append(f"harness.{field_name}")
                            elif isinstance(explicit, Mapping) and explicit.get("*") in ("allow", "deny") and explicit["*"] != expected_action:
                                invalid.append(f"harness.{field_name}")
                    elif isinstance(resolved_permissions, str) and resolved_permissions != expected_action:
                        invalid.append(f"harness.{field_name}")
        provider, model = builder.provider.provider(), builder.provider.model()
        if provider is not None: provided.append("provider.provider")
        if model is not None: provided.append("model")
        if provider is not None and (model is None or model.provider != provider.name or model.api_format != provider.api_format):
            invalid.extend(("model",) if model is None else ("model.provider", "model.api_format"))
        if model is not None and model.effort is not None and provider is not None and model.effort not in {
                "none", "minimal", "low", "medium", "high", "xhigh", "max"}:
            invalid.append("model.effort")
        environment = dict(os.environ)
        environment.update(builder.env.env_vals())
        executable = cls.executable(environment)
        if executable is None: invalid.append("opencode executable")
        else:
            provided.append("opencode executable")
            if builder.env.mode() == "host":
                try:
                    probe = subprocess.run([str(executable), "--version"], capture_output=True, text=True,
                                           timeout=10, env=environment, check=False)
                    match = cls.VERSION_PATTERN.fullmatch((probe.stdout or probe.stderr).strip())
                    if probe.returncode:
                        invalid.append(f"opencode version (probe exited with code {probe.returncode})")
                    elif match is None: invalid.append("opencode version (unrecognized output; requires >= 1.19.4)")
                    elif tuple(map(int, match.groups())) < (1, 19, 4):
                        invalid.append(f"opencode version (incompatible version {'.'.join(match.groups())}; requires >= 1.19.4)")
                    else: provided.append("opencode version")
                except subprocess.TimeoutExpired: invalid.append("opencode version (probe timed out after 10 seconds)")
                except (OSError, subprocess.SubprocessError): invalid.append("opencode version (probe execution failed)")
        if invalid:
            raise ValueError(f"OpenCode configuration: provided fields {sorted(provided)}; missing or invalid fields {sorted(set(invalid))}")

    @classmethod
    def parseModelListing(cls, text: str):
        entries = []
        seen = set()
        index = 0
        while index < len(text):
            while index < len(text) and text[index].isspace():
                index += 1
            if index == len(text): break
            if (newline := text.find("\n", index)) < 0:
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
            entries.append((provider, name, value))
        return tuple(entries)

    @classmethod
    def getProvidedModelList(cls):
        executable = cls.executable(os.environ)
        if executable is None:
            raise RuntimeError("OpenCode model discovery failed")
        try:
            process = subprocess.run([str(executable), "models", "--verbose"], capture_output=True,
                                     text=True, timeout=30, check=False, env=dict(os.environ))
        except (OSError, subprocess.SubprocessError):
            raise RuntimeError("OpenCode model discovery failed") from None
        if process.returncode: raise RuntimeError("OpenCode model discovery failed")
        models = []
        for provider, name, value in cls.parseModelListing(process.stdout):
            api = value.get("api")
            if not isinstance(api, dict) or not isinstance(npm := api.get("npm"), str) or not npm:
                raise ValueError("Invalid OpenCode model metadata")
            if npm not in {"@ai-sdk/openai", "@ai-sdk/openai-compatible"}:
                continue
            api_format = ApiFormat.OPENAI if npm == "@ai-sdk/openai" else ApiFormat.OPENAI_COMPATIBLE
            limits, variants = value.get("limit"), value.get("variants", {})
            if not isinstance(limits, dict) or not isinstance(variants, dict):
                raise ValueError("Invalid OpenCode model metadata")
            if any(type(limits.get(key)) is not int or limits[key] <= 0 for key in ("context", "output")) or any(not key or not isinstance(item, dict) for key, item in variants.items()):
                raise ValueError("Invalid OpenCode model limits or variants")
            models.append(ModelSpec(provider, api_format, name, tuple(variants), None, limits["context"], limits["output"]))
        return tuple(models)

    @classmethod
    def getRequiredPaths(cls, env_vals, home_cache):
        found = cls.executable(env_vals)
        if found is None:
            raise FileNotFoundError("OpenCode executable is unavailable")
        paths = [(found, False), (found.resolve(), False)]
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
