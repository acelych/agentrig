"""Codex CLI execution and product construction."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import shutil
import tempfile
import tomllib
from uuid import uuid4

from ...base import Harness, HarnessFactory
from ....utils.config import ApiFormat, ModelSpec
from ....utils.misc import Json, Status
from .serializer import CodexContext, CodexSerializer


class CodexHarness(Harness):
    """Run one ephemeral Codex process; all replay state is supplied by the context."""

    def _record(self, hctx, line, emit):
        if not line.strip():
            return
        value = Json.loads(line)
        if not isinstance(value, Mapping):
            raise ValueError("Codex JSONL record must be an object")
        kind = value.get("type")
        if kind == "thread.started":
            thread_id = value.get("thread_id")
            if not isinstance(thread_id, str) or not CodexHarnessFactory.validThreadId(thread_id):
                raise ValueError("Codex returned an invalid thread id")
            hctx.thread_id = thread_id
            return
        if kind in {"item.completed", "item.failed"}:
            item = value.get("item")
            if not isinstance(item, Mapping):
                raise ValueError("Codex completed item is malformed")
            item_type = item.get("type")
            if item_type == "tool_call" and set(item) == {"id", "type", "tool"} and kind == "item.completed":
                # exec brackets zero or more concrete items. Its completion says nothing
                # about their success, and has no arguments or result of its own.
                if not all(isinstance(item[key], str) and item[key] for key in ("id", "tool")):
                    raise ValueError("Malformed Codex tool marker")
                return
            if item_type in {"reasoning", "agent_message", "command_execution", "file_change",
                             "mcp_tool_call", "collab_tool_call", "web_search", "todo_list", "tool_call"}:
                status = item.get("status")
                if kind == "item.failed":
                    status = "failed"
                if status not in {None, "completed", "failed"}:
                    raise ValueError("Codex completed item has an invalid status")
                event = dict(item)
                event["status"] = status or "completed"
                hctx.events.append(event)
                emit(CodexContext(None, (), hctx.prompt, (), hctx.workspace, events=[event]))
            elif item_type == "error":
                if item.get("severity") == "error":
                    hctx.events.append({"type": "error", "message": item.get("message", "")})
            else:
                raise ValueError("Unsupported completed Codex item")
            return
        if kind == "turn.completed":
            usage = value.get("usage")
            if isinstance(usage, Mapping):
                total = usage.get("total_tokens")
                if type(total) is int and total >= 0:
                    hctx.token_usage = total
                else:
                    inp = usage.get("input_tokens")
                    out = usage.get("output_tokens")
                    if type(inp) is int and inp >= 0 and type(out) is int and out >= 0:
                        hctx.token_usage = inp + out
            hctx.events.append({"type": "turn.completed", "status": "completed", "usage": usage})
            return
        if kind in {"error", "turn.failed"}:
            hctx.events.append({"type": kind, "message": value.get("message", value.get("error", ""))})
            return
        if kind in {"turn.started", "item.started", "item.updated"}:
            return
        raise ValueError("Unknown Codex JSONL record")

    def _tomlInlineTable(self, values):
        return "{ " + ", ".join(
            f"{json.dumps(str(key), ensure_ascii=False)} = {json.dumps(str(value), ensure_ascii=False)}"
            for key, value in values.items()
        ) + " }"

    def _config(self, hctx, directory):
        model = self.cfg.provider.model
        spec = self.cfg.provider.spec
        if model is None or spec is None:
            raise ValueError("Codex requires a provider and model")
        options = self.cfg.harness.options
        if "sandbox" in options:
            sandbox_mode = options["sandbox"]
        else:
            sandbox_mode = "danger-full-access" if self.cfg.harness.allow_commands is True else "read-only"
        if self.cfg.env.mode == "sandbox" and sandbox_mode == "workspace-write":
            sandbox_mode = "danger-full-access"
        search_enabled = options["search"] if "search" in options else (self.cfg.harness.allow_web is True)
        lines = [
            f'model = {json.dumps(model.name)}',
            f'model_provider = {json.dumps(spec.name)}',
            'approval_policy = "never"',
            f'sandbox_mode = {json.dumps(sandbox_mode)}',
        ]
        if self.cfg.harness.auto_compact is False:
            lines.append("model_auto_compact_token_limit = 1000000000")
        if model.effort:
            lines.append(f'model_reasoning_effort = {json.dumps(model.effort)}')
        if search_enabled:
            lines.append('web_search = "live"')
        if hctx.system is not None:
            lines.append(f'model_instructions_file = {json.dumps(str(directory / "model-instructions.md"), ensure_ascii=False)}')
        provider_name = json.dumps(spec.name, ensure_ascii=False)
        header_env = {}
        env_headers = {}
        for index, (key, value) in enumerate(spec.headers.items()):
            env_name = f"AGENTRIG_CODEX_HEADER_{index}"
            env_headers[key] = env_name
            header_env[env_name] = value
        (directory / "config.toml").write_text(
            "\n".join(lines) + "\n[model_providers." + provider_name + "]\n"
            f'name = {json.dumps(spec.name)}\nbase_url = {json.dumps(spec.gateway)}\n'
            'wire_api = "responses"\nenv_key = "AGENTRIG_CODEX_API_KEY"\n'
            + f'env_http_headers = {self._tomlInlineTable(env_headers)}\n',
            encoding="utf-8",
        )
        return header_env, sandbox_mode

    def run(self, execution, hctx: CodexContext, emit) -> Status:
        run_holder = []
        try:
            status = self._run(execution, hctx, emit, run_holder)
        except BaseException:
            if run_holder:
                self._cleanup(run_holder[0])
            raise
        if run_holder and not all(self._cleanup(path) for path in reversed(run_holder)):
            return Status.FAILED("stage=cleanup; failed to remove Codex run directory")
        return status

    def _run(self, execution, hctx: CodexContext, emit, run_holder) -> Status:
        environment = dict(self.cfg.env.getEnv())
        executable = CodexHarnessFactory.executable(environment)
        if executable is None:
            return Status.FAILED("stage=prepare; codex executable not found")
        root = self._runRoot()
        if root is None:
            return Status.FAILED("stage=prepare; Codex run root is unavailable")
        run_dir = None
        try:
            run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=root))
            run_holder.append(run_dir)
            if run_dir.is_symlink() or not run_dir.is_dir():
                return Status.FAILED("stage=prepare; Codex run directory is invalid")
            header_env, sandbox_mode = self._config(hctx, run_dir)
            if hctx.system is not None:
                instruction_file = run_dir / "model-instructions.md"
                instruction_file.write_text(hctx.system + "\n", encoding="utf-8")
            env = dict(environment)
            env.update({"CODEX_HOME": str(run_dir), "AGENTRIG_CODEX_API_KEY": self.cfg.provider.spec.api_key, **header_env})
            temp_dir = run_dir / "tmp"
            temp_dir.mkdir(mode=0o700)
            env["TMPDIR"] = str(temp_dir)
            if hctx.thread_id is None:
                command = [str(executable), "exec", "--ephemeral", "--json", "--skip-git-repo-check",
                           "--sandbox", sandbox_mode]
            else:
                self._writeRollout(hctx, run_dir)
                command = [str(executable), "exec", "resume", "--ephemeral", "--json", "--skip-git-repo-check",
                           ]
            for file in hctx.files:
                command.extend(["-i", str(file.path)])
            if hctx.thread_id is None:
                extra_dirs = []
                if self.cfg.clits is not None and self.cfg.clits.socket_dir is not None:
                    extra_dirs.append(self.cfg.clits.socket_dir)
                for path, writable in self.cfg.env.paths:
                    if writable:
                        extra_dirs.append(path)
                seen = set()
                for path in extra_dirs:
                    value = str(path)
                    if value not in seen:
                        command.extend(["--add-dir", value])
                        seen.add(value)
            if hctx.thread_id is not None:
                command.append(hctx.thread_id)
            command.append("-")
            run = execution.execute(command, stdin=hctx.prompt, env=env,
                                    on_stdout=lambda line: self._record(hctx, line, emit))
            if run.status == Status.CANCELLED or execution.cancellationRequested():
                return Status.CANCELLED

            api_format = self.cfg.provider.model.api_format

            def isContextOverflow(payload) -> bool:
                if isinstance(payload, Mapping):
                    if api_format.isContextOverflow(code=payload.get("code")):
                        return True
                    return any(key in payload and isContextOverflow(payload[key]) for key in ("message", "error"))
                return api_format.isContextOverflow(message=payload)

            error_events = [event for event in hctx.events if event.get("type") in {"error", "turn.failed"}]
            error_summary = "; ".join(
                str(event.get("message") or event.get("type")) for event in error_events[:3]
            )
            if run.status != Status.SUCCEEDED:
                if (run.status == Status.FAILED and error_events
                        and any(isContextOverflow(event.get("message")) for event in error_events)):
                    return Status.FAILED_CONTEXT_OVERFLOW(f"stage=exec; {error_summary}")
                detail = run.error or run.stderr.strip() or error_summary or "codex exec failed"
                return run.status(f"stage=exec; returncode={run.returncode}; {detail}")
            if error_events:
                if any(isContextOverflow(event.get("message")) for event in error_events):
                    return Status.FAILED_CONTEXT_OVERFLOW(f"stage=exec; {error_summary}")
                return Status.FAILED(f"stage=exec; {error_summary}")
            completed = [event for event in hctx.events if event.get("type") == "turn.completed"]
            answers = [event for event in hctx.events if event.get("type") == "agent_message"]
            if len(completed) != 1 or not answers:
                return Status.FAILED(
                    f"stage=exec; expected 1 turn.completed and >=1 agent_message, "
                    f"got completed={len(completed)}, answers={len(answers)}"
                )
            return Status.SUCCEEDED
        except NotImplementedError as error:
            if error.args and isinstance(error.args[0], Status):
                return error.args[0] if error.args[0].desc is not None else error.args[0]("stage=exec; unsupported")
            reason = " ".join(str(error).split())
            return Status.UNSUPPORTED(f"stage=exec; {reason}" if reason else "stage=exec; unsupported")
        except (OSError, TypeError, ValueError, json.JSONDecodeError) as error:
            return Status.FAILED(f"stage=exec; {type(error).__name__}: {error}")

    def _cleanup(self, run_dir):
        try:
            shutil.rmtree(run_dir)
        except OSError:
            return False
        return True

    def _runRoot(self):
        if self.cfg.env.owned_paths:
            root = self.cfg.env.owned_paths[0]
            if root.is_symlink() or not root.is_dir():
                return None
            return root
        parent = self.cfg.env.home_cache
        root = parent / "codex"
        if parent.is_symlink() or not parent.is_dir():
            return None
        if root.exists() or root.is_symlink():
            return None if root.is_symlink() or not root.is_dir() else root
        try:
            root.mkdir(mode=0o700)
        except OSError:
            return None
        return root

    def _writeRollout(self, hctx, run_dir):
        if not hctx.thread_id or not CodexHarnessFactory.validThreadId(hctx.thread_id):
            raise ValueError("Invalid Codex thread id")
        target = run_dir / "sessions" / "2026" / "01" / "01"
        target.mkdir(parents=True)
        path = target / f"rollout-2026-01-01T00-00-00-{hctx.thread_id}.jsonl"
        meta = {"id": hctx.thread_id, "session_id": hctx.thread_id, "timestamp": "2026-01-01T00:00:00Z",
                "cwd": str(hctx.workspace), "originator": "agentrig", "cli_version": "0.179.0",
                "source": "cli", "model_provider": self.cfg.provider.spec.name}
        records = [{"timestamp": "2026-01-01T00:00:00Z", "ordinal": 0,
                    "type": "session_meta", "payload": meta}, *hctx.rollout]
        if any(not isinstance(record, Mapping) or record.get("ordinal") != ordinal
               for ordinal, record in enumerate(records)):
            raise ValueError("Codex rollout ordinals must strictly increase from zero")
        path.write_text("\n".join(json.dumps(record, ensure_ascii=False) for record in records) + "\n", encoding="utf-8")


class CodexHarnessFactory(HarnessFactory):
    """Create Codex with only orthogonal non-interactive options."""

    name = "codex"

    @staticmethod
    def validThreadId(value):
        if not isinstance(value, str):
            return False
        try:
            parts = value.split("-")
            return len(parts) == 5 and all(parts) and all(int(part, 16) >= 0 for part in parts)
        except ValueError:
            return False

    @classmethod
    def setCfgBuilderOptions(cls, cfg_builder, default=False):
        return None

    @classmethod
    def canCfgBuilderWorks(cls, builder):
        options = builder.harness.options()
        if set(options) - {"sandbox", "search"}:
            raise ValueError("Codex configuration has invalid harness.options")
        if "sandbox" in options and options["sandbox"] not in {"read-only", "workspace-write", "danger-full-access"}:
            raise ValueError("Codex configuration has invalid sandbox")
        if "search" in options and type(options["search"]) is not bool:
            raise ValueError("Codex configuration has invalid search")
        allow_commands = builder.harness.allow_commands()
        if allow_commands is not None and "sandbox" in options:
            sandbox = options["sandbox"]
            if allow_commands is True and sandbox == "read-only":
                raise ValueError("Codex harness.allow_commands=True conflicts with options.sandbox='read-only'")
            if allow_commands is False and sandbox in {"workspace-write", "danger-full-access"}:
                raise ValueError(f"Codex harness.allow_commands=False conflicts with options.sandbox={sandbox!r}")
        allow_web = builder.harness.allow_web()
        if allow_web is not None and "search" in options and options["search"] is not allow_web:
            raise ValueError(f"Codex harness.allow_web={allow_web} conflicts with options.search={options['search']}")
        if builder.harness.auto_prune() is True:
            raise ValueError("Codex does not support harness.auto_prune=True")
        if builder.harness.allow_subagents() is True:
            raise ValueError("Codex does not support harness.allow_subagents=True")
        spec, model = builder.provider.provider(), builder.provider.model()
        if spec is None or model is None:
            raise ValueError("Codex configuration requires provider and model")
        if spec.name != model.provider or spec.api_format != model.api_format:
            raise ValueError("Codex provider and model do not match")
        if model.effort is not None and (not isinstance(model.effort, str) or not model.effort.strip()):
            raise ValueError("Codex configuration has invalid model.effort")
        environment = dict(os.environ)
        environment.update(builder.env.env_vals())
        if cls.executable(environment) is None:
            raise ValueError("Codex executable is unavailable")

    @classmethod
    def getProvidedModelList(cls) -> tuple[ModelSpec, ...]:
        codex_home_env = os.environ.get("CODEX_HOME")
        codex_dir = Path(codex_home_env) if codex_home_env else Path.home() / ".codex"
        models: list[ModelSpec] = []
        index_by_name: dict[str, int] = {}

        cache_path = codex_dir / "models_cache.json"
        if cache_path.exists() and not cache_path.is_symlink() and cache_path.is_file():
            try:
                document = Json.loads(cache_path.read_text(encoding="utf-8"))
                entries = document.get("models") if isinstance(document, dict) else None
                if isinstance(entries, list):
                    for item in entries:
                        if not isinstance(item, dict):
                            continue
                        slug = item.get("slug")
                        if not isinstance(slug, str) or not slug.strip() or slug in index_by_name:
                            continue
                        raw_levels = item.get("supported_reasoning_levels")
                        efforts_list: list[str] = []
                        if isinstance(raw_levels, list):
                            for level in raw_levels:
                                if not isinstance(level, dict):
                                    continue
                                effort = level.get("effort")
                                if isinstance(effort, str) and effort.strip() and effort not in efforts_list:
                                    efforts_list.append(effort)
                        raw_ctx = item.get("context_window")
                        context_window = raw_ctx if type(raw_ctx) is int and raw_ctx > 0 else None
                        raw_max = item.get("max_output_tokens")
                        max_tokens = raw_max if type(raw_max) is int and raw_max > 0 else None
                        index_by_name[slug] = len(models)
                        models.append(ModelSpec(
                            cls.name, ApiFormat.OPENAI, slug,
                            tuple(efforts_list), None, context_window, max_tokens,
                        ))
            except (OSError, ValueError, TypeError):
                pass

        config_path = codex_dir / "config.toml"
        if config_path.exists() and not config_path.is_symlink() and config_path.is_file():
            try:
                with config_path.open("rb") as stream:
                    config_doc = tomllib.load(stream)
                model_name = config_doc.get("model")
                raw_window = config_doc.get("model_context_window")
                if (isinstance(model_name, str) and model_name.strip()
                        and type(raw_window) is int and raw_window > 0):
                    if model_name in index_by_name:
                        idx = index_by_name[model_name]
                        existing = models[idx]
                        models[idx] = ModelSpec(
                            existing.provider, existing.api_format, existing.name,
                            existing.efforts, existing.effort, raw_window, existing.max_tokens,
                        )
                    else:
                        index_by_name[model_name] = len(models)
                        models.append(ModelSpec(
                            cls.name, ApiFormat.OPENAI, model_name,
                            (), None, raw_window, None,
                        ))
            except (OSError, ValueError, TypeError):
                pass

        return tuple(models)

    @classmethod
    def getRequiredPaths(cls, env_vals, home_cache):
        executable = cls.executable(env_vals)
        if executable is None:
            raise FileNotFoundError("Codex executable is unavailable")
        executable = Path(executable)
        return tuple(dict.fromkeys(((executable, False), (executable.resolve(), False))))

    @staticmethod
    def executable(env_vals):
        found = shutil.which("codex", path=env_vals.get("PATH"))
        if found is None:
            return None
        path = Path(found)
        return path if path.is_file() and os.access(path, os.X_OK) else None

    @classmethod
    def getOwnedPaths(cls, env_vals, home_cache):
        root = Path(home_cache).absolute() / "codex"
        return (root / f"agent-{uuid4().hex}",)

    @classmethod
    def getHarness(cls, config):
        return CodexHarness(config, CodexSerializer())
