"""Codex CLI execution and product construction."""

from __future__ import annotations

from collections.abc import Mapping
import json
import os
from pathlib import Path
import shutil
import tempfile
from uuid import uuid4

from ...base import Harness, HarnessFactory
from ....utils.misc import Status
from .serializer import CodexContext, CodexSerializer


class CodexHarness(Harness):
    """Run one ephemeral Codex process; all replay state is supplied by the context."""

    def _record(self, hctx, line):
        if not line.strip():
            return
        value = json.loads(line)
        if not isinstance(value, Mapping):
            raise ValueError("Codex JSONL record must be an object")
        kind = value.get("type")
        if kind == "thread.started":
            thread_id = value.get("thread_id")
            if not isinstance(thread_id, str) or not CodexHarnessFactory.validThreadId(thread_id):
                raise ValueError("Codex returned an invalid thread id")
            hctx.thread_id = thread_id
            return
        if kind == "item.completed":
            item = value.get("item")
            if not isinstance(item, Mapping):
                raise ValueError("Codex completed item is malformed")
            item_type = item.get("type")
            if item_type in {"reasoning", "agent_message", "command_execution"}:
                hctx.events.append(dict(item) | {"status": "completed"})
            elif item_type == "error":
                if item.get("severity") == "error":
                    hctx.events.append({"type": "error", "message": item.get("message", "")})
            elif item_type in {"web_search_call"}:
                return
            elif isinstance(item.get("id"), str) and isinstance(item.get("name"), str) \
                    and isinstance(item.get("input"), Mapping) and isinstance(item.get("output"), Mapping):
                hctx.events.append({"type": "custom_tool_call", "status": "completed", **dict(item)})
            else:
                raise ValueError("Unsupported completed Codex item")
            return
        if kind == "turn.completed":
            hctx.events.append({"type": "turn.completed", "status": "completed", "usage": value.get("usage")})
            return
        if kind in {"turn.started", "item.started"}:
            return
        raise ValueError("Unknown Codex JSONL record")

    def _config(self, hctx, directory):
        model = self.cfg.provider.model
        spec = self.cfg.provider.spec
        if model is None or spec is None:
            raise ValueError("Codex requires a provider and model")
        lines = [
            f'model = {json.dumps(model.name)}',
            f'model_provider = {json.dumps(spec.name)}',
            'approval_policy = "never"',
            f'sandbox_mode = {json.dumps(self.cfg.harness.options["sandbox"])}',
        ]
        if model.effort:
            lines.append(f'model_reasoning_effort = {json.dumps(model.effort)}')
        if self.cfg.harness.options.get("search"):
            lines.append('web_search = "live"')
        (directory / "config.toml").write_text(
            "\n".join(lines) + "\n[model_providers." + spec.name + "]\n"
            f'name = {json.dumps(spec.name)}\nbase_url = {json.dumps(spec.gateway)}\n'
            'wire_api = "responses"\nenv_key = "AGENTRIG_CODEX_API_KEY"\n'
            + f'http_headers = {json.dumps(dict(spec.headers), ensure_ascii=False)}\n',
            encoding="utf-8",
        )

    def run(self, execution, hctx: CodexContext, emit) -> Status:
        executable = shutil.which("codex", path=self.cfg.env.getEnv().get("PATH", ""))
        if executable is None:
            return Status.FAILED
        root = self._runRoot()
        if root is None:
            return Status.FAILED
        run_dir = None
        try:
            run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=root))
            if run_dir.is_symlink() or not run_dir.is_dir():
                return Status.FAILED
            self._config(hctx, run_dir)
            if hctx.system is not None:
                instruction_file = run_dir / "model-instructions.md"
                instruction_file.write_text(hctx.system, encoding="utf-8")
                with instruction_file.open("a", encoding="utf-8") as stream:
                    stream.write("\n")
                config_path = run_dir / "config.toml"
                config_path.write_text(config_path.read_text(encoding="utf-8") +
                                       f'model_instructions_file = {json.dumps(str(instruction_file))}\n', encoding="utf-8")
            env = {"CODEX_HOME": str(run_dir), "AGENTRIG_CODEX_API_KEY": self.cfg.provider.spec.api_key}
            if hctx.thread_id is None:
                command = [executable, "exec", "--ephemeral", "--json", "--skip-git-repo-check",
                           "--sandbox", self.cfg.harness.options["sandbox"]]
            else:
                self._writeRollout(hctx, run_dir)
                command = [executable, "exec", "resume", "--ephemeral", "--json", "--skip-git-repo-check",
                           hctx.thread_id]
            if self.cfg.harness.options.get("profile"):
                command[2:2] = ["--profile", self.cfg.harness.options["profile"]]
            for file in hctx.files:
                command.extend(["-i", str(file.path)])
            command.append(hctx.prompt)
            run = execution.execute(command, stdin="", env=env, on_stdout=lambda line: self._record(hctx, line))
            if run.status is Status.CANCELLED or execution.cancellationRequested():
                return Status.CANCELLED
            if run.status is not Status.SUCCEEDED:
                return run.status
            errors = [event.get("message", "") for event in hctx.events if event.get("type") == "error"]
            if any("image" in message.lower() for message in errors if isinstance(message, str)):
                return Status.UNSUPPORTED_IMAGE
            if any("pdf" in message.lower() for message in errors if isinstance(message, str)):
                return Status.UNSUPPORTED_PDF
            completed = [event for event in hctx.events if event.get("type") == "turn.completed"]
            answers = [event for event in hctx.events if event.get("type") == "agent_message"]
            if len(completed) != 1 or not answers:
                return Status.FAILED
            emit(hctx)
            return Status.SUCCEEDED
        except NotImplementedError as error:
            return error.args[0] if error.args and isinstance(error.args[0], Status) else Status.UNSUPPORTED
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            return Status.FAILED
        finally:
            if run_dir is not None:
                shutil.rmtree(run_dir, ignore_errors=True)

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
        current = dict(cfg_builder.harness.options())
        current.setdefault("sandbox", "read-only")
        current.setdefault("search", False)
        cfg_builder.harness.options(current)

    @classmethod
    def canCfgBuilderWorks(cls, builder):
        options = builder.harness.options()
        if set(options) - {"sandbox", "profile", "search"}:
            raise ValueError("Codex configuration has invalid harness.options")
        if options.get("sandbox", "read-only") not in {"read-only", "workspace-write"}:
            raise ValueError("Codex configuration has invalid sandbox")
        if "profile" in options and (not isinstance(options["profile"], str) or not options["profile"].strip()):
            raise ValueError("Codex configuration has invalid profile")
        if type(options.get("search", False)) is not bool:
            raise ValueError("Codex configuration has invalid search")
        spec, model = builder.provider.provider(), builder.provider.model()
        if spec is None or model is None:
            raise ValueError("Codex configuration requires provider and model")
        if spec.name != model.provider or spec.api_format != model.api_format:
            raise ValueError("Codex provider and model do not match")
        if model.effort is not None and (not isinstance(model.effort, str) or not model.effort.strip()):
            raise ValueError("Codex configuration has invalid model.effort")
        environment = dict(os.environ)
        environment.update(builder.env.env_vals())
        if shutil.which("codex", path=environment.get("PATH")) is None:
            raise ValueError("Codex executable is unavailable")

    @classmethod
    def getHarnessOptions(cls):
        return {"sandbox": "read-only", "search": False}

    @classmethod
    def canExecuteCommands(cls, builder):
        return builder.harness.options().get("sandbox", "read-only") == "workspace-write"

    @classmethod
    def getRequiredPaths(cls, env_vals, home_cache):
        executable = shutil.which("codex", path=env_vals.get("PATH", ""))
        if executable is None:
            raise FileNotFoundError("Codex executable is unavailable")
        return tuple((path, False) for path in cls.getPosixRuntimePaths(Path(executable)))

    @classmethod
    def getOwnedPaths(cls, env_vals, home_cache):
        root = Path(home_cache).absolute() / "codex"
        return (root / f"agent-{uuid4().hex}",)

    @classmethod
    def getHarness(cls, config):
        return CodexHarness(config, CodexSerializer())
