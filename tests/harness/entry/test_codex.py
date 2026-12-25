"""Codex product tests using local values and a scripted execution."""

import json
import http.server
import os
from pathlib import Path
import shutil
import subprocess
import threading
from types import SimpleNamespace

import pytest

from agentrig import Agent, File, AgentContext, Answer, BashToolCall, CliTool, Compaction, CustomToolCall, PersistContext, Prompt, Reasoning
from agentrig.harness.entry.codex import CodexContext, CodexHarnessFactory, CodexSerializer
from agentrig.utils.config import AgentConfig, ApiFormat, EnvConfig, HarnessConfig, ModelSpec, ProviderConfig, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder, EnvConfigBuilder
from agentrig.utils.misc import Status
from agentrig.exec import Execution


def config(tmp_path, *, sandbox="read-only", owned=None, spec=None, model=None, env_vals=None):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    home = tmp_path / "home"
    (home / "cache").mkdir(parents=True)
    builder = AgentConfigBuilder().harness.name("codex").harness.options({"sandbox": sandbox, "search": False})
    paths = () if owned is None else ((owned, True),)
    env = EnvConfig(workspace, paths=paths, env_vals=env_vals, mode="host", owned_paths=() if owned is None else (owned,),
                    home=home, home_contexts=home / "contexts", home_cache=home / "cache")
    return AgentConfig(harness=HarnessConfig("codex", builder.harness.options()),
                       provider=ProviderConfig(spec, model), env=env, builder=builder)


def provider():
    model = ModelSpec("local", ApiFormat.OPENAI_COMPATIBLE, "model", ("low",), "low")
    return ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE, "http://127.0.0.1:1", "secret", (model,), {"X-Test": "ok"}), model


class ResponsesChainHandler(http.server.BaseHTTPRequestHandler):
    """A small Responses server that exercises Codex's real tool loop."""

    requests = []
    command = "printf chain-command; exit 1"
    answer = "chain answer"
    force_tool = True
    workdir = None

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(size))
        self.__class__.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}, request))
        use_tool = self.__class__.force_tool and len(self.__class__.requests) == 1
        response_id = f"resp-{len(self.__class__.requests)}"
        response = {"id": response_id, "object": "response", "status": "in_progress",
                    "output": [], "parallel_tool_calls": False}
        events = [{"type": "response.created", "response": response}]
        if use_tool:
            arguments_value = {"cmd": self.__class__.command}
            if self.__class__.workdir is not None:
                arguments_value["workdir"] = self.__class__.workdir
            arguments = json.dumps(arguments_value)
            reasoning = {"id": "reasoning-1", "type": "reasoning", "summary": [], "status": "in_progress"}
            events.extend([
                {"type": "response.output_item.added", "output_index": 0, "item": reasoning},
                {"type": "response.reasoning_summary_part.added", "item_id": "reasoning-1",
                 "output_index": 0, "summary_index": 0, "part": {"type": "summary_text", "text": ""}},
                {"type": "response.reasoning_summary_text.delta", "item_id": "reasoning-1",
                 "output_index": 0, "summary_index": 0, "delta": "chain reasoning"},
                {"type": "response.reasoning_summary_text.done", "item_id": "reasoning-1",
                 "output_index": 0, "summary_index": 0, "text": "chain reasoning"},
                {"type": "response.reasoning_summary_part.done", "item_id": "reasoning-1",
                 "output_index": 0, "summary_index": 0, "part": {"type": "summary_text", "text": "chain reasoning"}},
                {"type": "response.output_item.done", "output_index": 0, "item": {
                    **reasoning, "summary": [{"type": "summary_text", "text": "chain reasoning"}],
                    "status": "completed",
                }},
                {"type": "response.output_item.added", "output_index": 1, "item": {
                    "id": "call-1", "type": "function_call", "call_id": "call-1",
                    "name": "exec_command", "arguments": "",
                }},
                {"type": "response.function_call_arguments.delta", "item_id": "call-1",
                 "output_index": 1, "delta": arguments},
                {"type": "response.function_call_arguments.done", "item_id": "call-1",
                 "output_index": 1, "arguments": arguments, "name": "exec_command", "call_id": "call-1"},
                {"type": "response.output_item.done", "output_index": 1, "item": {
                    "id": "call-1", "type": "function_call", "call_id": "call-1", "name": "exec_command",
                    "arguments": arguments, "status": "completed",
                }},
            ])
        else:
            answer_id = f"answer-{len(self.__class__.requests)}"
            events.extend([
            {"type": "response.output_item.added", "output_index": 0, "item": {
                "id": answer_id, "type": "message", "role": "assistant", "content": [], "status": "in_progress",
            }},
            {"type": "response.output_text.delta", "item_id": answer_id, "output_index": 0,
             "content_index": 0, "delta": self.__class__.answer},
            {"type": "response.output_text.done", "item_id": answer_id, "output_index": 0,
             "content_index": 0, "text": self.__class__.answer},
            {"type": "response.output_item.done", "item": {
                "id": answer_id, "type": "message", "role": "assistant",
                "content": [{"type": "output_text", "text": self.__class__.answer}],
                "status": "completed",
            }}])
        output = [event["item"] for event in events if event["type"] == "response.output_item.done"]
        events.append({"type": "response.completed", "response": {
            "id": response_id, "object": "response", "status": "completed", "output": output,
            "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2},
        }})
        events.append("[DONE]")
        body = "".join("data: [DONE]\n\n" if event == "[DONE]" else
                        f"data: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


class LoopbackCli(CliTool):
    name = "loopback_tool"
    desc = "A loopback tool for Codex E2E."

    def schema(self):
        return {"type": "object", "properties": {"value": {"type": "string"}},
                "required": ["value"], "additionalProperties": False}

    def hookReply(self, data):
        return {"answer": data["value"]}


@pytest.mark.unit
def test_codex_get_provided_model_list_cache_and_config_override(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    cache = {
        "models": [
            {
                "slug": "gpt-5",
                "supported_reasoning_levels": [{"effort": "low"}, {"effort": "high"}, {"effort": "low"}],
                "context_window": 200000,
                "max_output_tokens": 16384,
            },
            {
                "slug": "gpt-5-mini",
                "supported_reasoning_levels": [{"effort": "medium"}],
                "context_window": 128000,
            },
            {"slug": "gpt-5"},  # duplicate slug ignored
            {"slug": ""},       # invalid slug ignored
        ]
    }
    (codex_home / "models_cache.json").write_text(json.dumps(cache), encoding="utf-8")
    (codex_home / "config.toml").write_text(
        'model = "gpt-5"\nmodel_context_window = 400000\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    assert CodexHarnessFactory.getProvidedModelList() == (
        ModelSpec("codex", ApiFormat.OPENAI, "gpt-5", ("low", "high"), None, 400000, 16384),
        ModelSpec("codex", ApiFormat.OPENAI, "gpt-5-mini", ("medium",), None, 128000, None),
    )

    # config.toml appends a model not present in models_cache.json
    (codex_home / "config.toml").write_text(
        'model = "custom-codex-model"\nmodel_context_window = 256000\n',
        encoding="utf-8",
    )
    assert CodexHarnessFactory.getProvidedModelList() == (
        ModelSpec("codex", ApiFormat.OPENAI, "gpt-5", ("low", "high"), None, 200000, 16384),
        ModelSpec("codex", ApiFormat.OPENAI, "gpt-5-mini", ("medium",), None, 128000, None),
        ModelSpec("codex", ApiFormat.OPENAI, "custom-codex-model", (), None, 256000, None),
    )


@pytest.mark.unit
def test_codex_get_provided_model_list_missing_or_corrupt_returns_empty(tmp_path, monkeypatch):
    missing_dir = tmp_path / "does-not-exist"
    monkeypatch.setenv("CODEX_HOME", str(missing_dir))
    assert CodexHarnessFactory.getProvidedModelList() == ()

    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "models_cache.json").write_text("{not valid json", encoding="utf-8")
    (corrupt_dir / "config.toml").write_text("model = [broken", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(corrupt_dir))
    assert CodexHarnessFactory.getProvidedModelList() == ()


@pytest.mark.unit
def test_factory_options_and_abstract_flags(tmp_path, monkeypatch):
    spec, model = provider()
    builder = AgentConfigBuilder().harness.name("codex")
    builder.provider.provider(spec).provider.model(model)
    monkeypatch.setattr(CodexHarnessFactory, "executable", staticmethod(lambda env_vals: "/usr/bin/codex"))
    CodexHarnessFactory.setCfgBuilderOptions(builder)
    assert builder.harness.options() == {}
    CodexHarnessFactory.canCfgBuilderWorks(builder)

    builder.harness.allow_commands(True)
    CodexHarnessFactory.canCfgBuilderWorks(builder)

    builder.harness.options({"sandbox": "read-only"})
    with pytest.raises(ValueError, match="allow_commands"):
        CodexHarnessFactory.canCfgBuilderWorks(builder)

    builder.harness.allow_commands(False).harness.options({"sandbox": "danger-full-access"})
    with pytest.raises(ValueError, match="allow_commands"):
        CodexHarnessFactory.canCfgBuilderWorks(builder)

    web_conflict = AgentConfigBuilder().harness.name("codex").provider.provider(spec).provider.model(model)
    web_conflict.harness.allow_web(True).harness.options({"search": False})
    with pytest.raises(ValueError, match="allow_web"):
        CodexHarnessFactory.canCfgBuilderWorks(web_conflict)

    subagent_rejected = AgentConfigBuilder().harness.name("codex").provider.provider(spec).provider.model(model)
    subagent_rejected.harness.allow_subagents(True)
    with pytest.raises(ValueError, match="allow_subagents"):
        CodexHarnessFactory.canCfgBuilderWorks(subagent_rejected)

    prune_rejected = AgentConfigBuilder().harness.name("codex").provider.provider(spec).provider.model(model)
    prune_rejected.harness.auto_prune(True)
    with pytest.raises(ValueError, match="auto_prune"):
        CodexHarnessFactory.canCfgBuilderWorks(prune_rejected)

    projected_builder = AgentConfigBuilder().harness.name("codex").provider.provider(spec).provider.model(model)
    projected_builder.harness.allow_commands(True).harness.allow_web(True).harness.auto_compact(False)
    with projected_builder.build() as cfg:
        harness = CodexHarnessFactory.getHarness(cfg)
        hctx = CodexContext(None, (), "hi", (), cfg.env.workspace)
        _, sandbox_mode = harness._config(hctx, tmp_path)
        toml = (tmp_path / "config.toml").read_text(encoding="utf-8")
        assert sandbox_mode == "danger-full-access"
        assert 'sandbox_mode = "danger-full-access"' in toml
        assert 'web_search = "live"' in toml
        assert "model_auto_compact_token_limit = 1000000000" in toml

    builder.harness.allow_commands(None).harness.options({"sandbox": "invalid"})
    with pytest.raises(ValueError):
        CodexHarnessFactory.canCfgBuilderWorks(builder)
    with pytest.raises(ValueError):
        CodexHarnessFactory.canCfgBuilderWorks(AgentConfigBuilder().harness.name("codex"))


@pytest.mark.unit
def test_serializer_projection_and_minimal_rollout(tmp_path):
    spec, model = provider()
    image = tmp_path / "input.png"
    import struct
    import zlib
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    image.write_bytes(b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(b"\0\xff\0\0")) + chunk(b"IEND", b""))
    serializer = CodexSerializer()
    context = AgentContext(persist=PersistContext(system="base", instructions=["extra"], skills={"one": ("cue", "body")}),
                           turns=[Prompt(["old", {"one"}]), Answer("done"), Prompt([image, "next"])])
    product = serializer.serialize(context, tmp_path)
    assert product.prompt == "next"
    assert product.files == (File(image),)
    assert product.thread_id is not None
    assert product.rollout[0]["payload"]["role"] == "user"
    assert [record["ordinal"] for record in product.rollout] == list(range(1, len(product.rollout) + 1))
    assert product.system == "base\n\nextra\n\nSkill one\ncue\nbody"


@pytest.mark.unit
def test_stateless_multi_round_projection_is_stable_across_fork_and_load(tmp_path):
    serializer = CodexSerializer()
    first_context = AgentContext(turns=[Prompt("first")])
    first = serializer.serialize(first_context, tmp_path)
    assert first.rollout == ()
    assert first.thread_id is None

    first_context.turns.extend([Answer("done"), Prompt("second")])
    forked = first_context.fork()
    loaded = AgentContext.fromJson(first_context.toJson())
    projections = [serializer.serialize(value, tmp_path) for value in (first_context, forked, loaded)]
    assert projections[0].thread_id == projections[1].thread_id == projections[2].thread_id
    assert projections[0].rollout == projections[1].rollout == projections[2].rollout
    assert [record["ordinal"] for record in projections[0].rollout] == [1, 2]
    assert not any(hasattr(value, "session_id") or hasattr(value, "usage") for value in projections)


@pytest.mark.unit
def test_serializer_rejects_unsupported_history_and_pdf(tmp_path):
    pdf = tmp_path / "x.pdf"
    pdf.write_bytes(b"%PDF-1.7\n%%EOF")
    serializer = CodexSerializer()
    with pytest.raises(NotImplementedError):
        serializer.serialize(AgentContext(turns=[BashToolCall("c", Status.SUCCEEDED, "echo", "ok", "", workdir=tmp_path), Prompt("next")]), tmp_path)
    with pytest.raises(NotImplementedError) as error:
        serializer.serialize(AgentContext(turns=[Prompt([File(pdf)])]), tmp_path)
    assert error.value.args == (Status.UNSUPPORTED_PDF,)
    with pytest.raises(NotImplementedError):
        serializer.serialize(AgentContext(turns=[Prompt("old"), CustomToolCall("c", Status.SUCCEEDED, "other", "tool", {}, {}), Prompt("next")]), tmp_path)
    with pytest.raises(NotImplementedError):
        serializer.serialize(AgentContext(turns=[Prompt("old"), CustomToolCall("c", Status.SUCCEEDED, "codex", "tool", {}, {}), Prompt("next")]), tmp_path)
    product = serializer.serialize(AgentContext(turns=[Prompt("old"), BashToolCall("c", Status.FAILED, "echo", "", "", exit_code=1, error="failed"), Prompt("next")]), tmp_path)
    assert product.rollout[2]["payload"]["type"] == "function_call_output"
    with pytest.raises(NotImplementedError):
        old = Prompt("old")
        serializer.serialize(AgentContext(turns=[old, Compaction("summary", old.id), Prompt("next")]), tmp_path)


@pytest.mark.unit
def test_bash_rollout_has_paired_function_records(tmp_path):
    serializer = CodexSerializer()
    product = serializer.serialize(AgentContext(turns=[Prompt("old"), BashToolCall("call", Status.SUCCEEDED, "echo hi", "hi\n", "", exit_code=0), Prompt("next")]), tmp_path)
    assert [record["ordinal"] for record in product.rollout] == [1, 2, 3]
    assert product.rollout[1]["payload"]["type"] == "function_call"
    assert product.rollout[1]["payload"]["name"] == "exec_command"
    assert product.rollout[2]["payload"]["type"] == "function_call_output"


@pytest.mark.unit
def test_runtime_rollout_writes_session_meta_ordinal_zero(tmp_path):
    spec, model = provider()
    owned = tmp_path / "owned"
    owned.mkdir()
    cfg = config(tmp_path, owned=owned, spec=spec, model=model)
    harness = CodexHarnessFactory.getHarness(cfg)
    product = CodexSerializer().serialize(AgentContext(turns=[Prompt("old"), Answer("done"), Prompt("next")]), tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    harness._writeRollout(product, run_dir)
    rollout = next((run_dir / "sessions").rglob("*.jsonl")).read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["ordinal"] for line in rollout] == [0, 1, 2]


@pytest.mark.unit
def test_image_arguments_precede_prompt_and_stdin_is_closed(tmp_path, monkeypatch):
    spec, model = provider()
    owned = tmp_path / "owned"
    owned.mkdir()
    cfg = config(tmp_path, owned=owned, spec=spec, model=model)
    image = tmp_path / "picture.png"
    image.write_bytes(b"placeholder")
    harness = CodexHarnessFactory.getHarness(cfg)
    seen = {}

    class Execution:
        def cancellationRequested(self):
            return False

        def execute(self, argv, **kwargs):
            seen["argv"] = argv
            seen["stdin"] = kwargs["stdin"]
            seen["home"] = Path(kwargs["env"]["CODEX_HOME"])
            seen["tmp"] = Path(kwargs["env"]["TMPDIR"])
            instruction = Path(kwargs["env"]["CODEX_HOME"]) / "model-instructions.md"
            seen["instruction"] = instruction.read_text(encoding="utf-8")
            callback = kwargs["on_stdout"]
            callback(json.dumps({"type": "thread.started", "thread_id": "01234567-89ab-cdef-0123-456789abcdef"}))
            callback(json.dumps({"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "ok", "status": "completed"}}))
            callback(json.dumps({"type": "turn.completed"}))
            return SimpleNamespace(status=Status.SUCCEEDED)

    monkeypatch.setattr(CodexHarnessFactory, "executable", staticmethod(lambda env_vals: "/usr/bin/codex"))
    product = CodexContext("guide", (), "prompt", (File(image),), cfg.env.workspace)
    assert harness.run(Execution(), product, lambda _: None) == Status.SUCCEEDED
    assert seen["argv"].index("-i") < len(seen["argv"]) - 1
    assert seen["argv"][seen["argv"].index("-i") + 1] == str(image.resolve())
    assert seen["argv"][-1] == "-"
    assert seen["stdin"] == "prompt"
    assert seen["instruction"] == "guide\n"
    assert seen["tmp"].parent == seen["home"]
    assert not seen["home"].exists()


@pytest.mark.unit
def test_config_projects_provider_policy_search_headers_and_instruction_file(tmp_path):
    spec, model = provider()
    cfg = config(tmp_path, spec=spec, model=model)
    cfg.harness.options = {"sandbox": "read-only", "search": True}
    harness = CodexHarnessFactory.getHarness(cfg)
    run_dir = tmp_path / "run-config"
    run_dir.mkdir()
    product = CodexContext("system guidance", (), "hello", (), cfg.env.workspace)
    header_env, sandbox_mode = harness._config(product, run_dir)
    config_text = (run_dir / "config.toml").read_text(encoding="utf-8")
    assert sandbox_mode == "read-only"
    assert 'approval_policy = "never"' in config_text
    assert 'sandbox_mode = "read-only"' in config_text
    assert 'web_search = "live"' in config_text
    assert 'base_url = "http://127.0.0.1:1"' in config_text
    assert 'wire_api = "responses"' in config_text
    assert 'env_http_headers = { "X-Test" = "AGENTRIG_CODEX_HEADER_0" }' in config_text
    assert header_env == {"AGENTRIG_CODEX_HEADER_0": "ok"}
    assert '"ok"' not in config_text
    assert "secret" not in config_text


@pytest.mark.unit
def test_config_maps_workspace_write_to_danger_full_access_in_sandbox_mode(tmp_path):
    spec, model = provider()
    cfg = config(tmp_path, sandbox="workspace-write", spec=spec, model=model)
    product = CodexContext(None, (), "hello", (), cfg.env.workspace)

    host_dir = tmp_path / "run-host"
    host_dir.mkdir()
    _, host_sandbox = CodexHarnessFactory.getHarness(cfg)._config(product, host_dir)
    assert host_sandbox == "workspace-write"
    assert 'sandbox_mode = "workspace-write"' in (host_dir / "config.toml").read_text(encoding="utf-8")

    cfg.env.mode = "sandbox"
    sb_dir = tmp_path / "run-sandbox"
    sb_dir.mkdir()
    _, sb_sandbox = CodexHarnessFactory.getHarness(cfg)._config(product, sb_dir)
    assert sb_sandbox == "danger-full-access"
    assert 'sandbox_mode = "danger-full-access"' in (sb_dir / "config.toml").read_text(encoding="utf-8")

    cfg.harness.options = {"sandbox": "read-only", "search": False}
    ro_dir = tmp_path / "run-ro"
    ro_dir.mkdir()
    _, ro_sandbox = CodexHarnessFactory.getHarness(cfg)._config(product, ro_dir)
    assert ro_sandbox == "read-only"
    assert 'sandbox_mode = "read-only"' in (ro_dir / "config.toml").read_text(encoding="utf-8")


@pytest.mark.unit
def test_jsonl_translation_and_terminal_parsing(tmp_path, monkeypatch):
    spec, model = provider()
    owned = tmp_path / "owned"
    owned.mkdir()
    cfg = config(tmp_path, owned=owned, spec=spec, model=model)
    harness = CodexHarnessFactory.getHarness(cfg)
    lines = [
        {"type": "thread.started", "thread_id": "01234567-89ab-cdef-0123-456789abcdef"},
        {"type": "turn.started"},
        {"type": "item.completed", "item": {"id": "r", "type": "reasoning", "text": "thinking", "status": "completed"}},
        {"type": "item.completed", "item": {"id": "b", "type": "command_execution", "command": "echo hi", "aggregated_output": "hi\n", "exit_code": 0, "status": "completed"}},
        {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "answer", "status": "completed"}},
        {"type": "turn.completed", "usage": {"input_tokens": 1}},
    ]

    class Execution:
        def cancellationRequested(self):
            return False

        def execute(self, argv, **kwargs):
            for line in lines:
                kwargs["on_stdout"](json.dumps(line))
            return SimpleNamespace(status=Status.SUCCEEDED)

    monkeypatch.setattr(CodexHarnessFactory, "executable", staticmethod(lambda env_vals: "/usr/bin/codex"))
    product = CodexContext(None, (), "hello", (), cfg.env.workspace)
    emitted = []
    assert harness.run(Execution(), product, emitted.append) == Status.SUCCEEDED
    assert [event["type"] for event in product.events] == ["reasoning", "command_execution", "agent_message", "turn.completed"]
    assert product.events[0]["text"] == "thinking"
    assert not list(owned.iterdir())


@pytest.mark.unit
def test_runtime_fragments_do_not_merge_system_and_failed_command_status_survives(tmp_path):
    serializer = CodexSerializer()
    context = AgentContext(persist=PersistContext(system="caller"))
    fragment = CodexContext("generated", (), "next", (), tmp_path)
    CodexHarnessFactory.getHarness(config(tmp_path))._record(
        fragment, json.dumps({"type": "item.failed", "item": {
            "id": "failed-command", "type": "command_execution", "command": "false",
            "aggregated_output": "", "exit_code": 3,
        }}), lambda _: None)
    assert fragment.events[0]["status"] == "failed"
    _, turns = serializer.deserialize(context, fragment)
    assert context.persist.system == "caller"
    assert turns[0].status == Status.FAILED and turns[0].exit_code == 3


@pytest.mark.unit
def test_malformed_and_cancelled_results_fail_closed(tmp_path, monkeypatch):
    spec, model = provider()
    owned = tmp_path / "owned"
    owned.mkdir()
    cfg = config(tmp_path, owned=owned, spec=spec, model=model)
    harness = CodexHarnessFactory.getHarness(cfg)
    monkeypatch.setattr(CodexHarnessFactory, "executable", staticmethod(lambda env_vals: "/usr/bin/codex"))

    class Execution:
        def cancellationRequested(self):
            return True

        def execute(self, argv, **kwargs):
            return SimpleNamespace(status=Status.CANCELLED)

    assert harness.run(Execution(), CodexContext(None, (), "hello", (), cfg.env.workspace), lambda _: None) == Status.CANCELLED


@pytest.mark.integration
def test_fake_model_cli_integration(tmp_path, monkeypatch):
    spec, model = provider()
    cfg = config(tmp_path, spec=spec, model=model)
    fake = tmp_path / "codex"
    fake.write_text("#!/bin/sh\n"
                    "printf '%s\\n' '{\"type\":\"thread.started\",\"thread_id\":\"01234567-89ab-cdef-0123-456789abcdef\"}'\n"
                    "printf '%s\\n' '{\"type\":\"item.completed\",\"item\":{\"id\":\"answer\",\"type\":\"agent_message\",\"text\":\"fake answer\",\"status\":\"completed\"}}'\n"
                    "printf '%s\\n' '{\"type\":\"turn.completed\",\"usage\":{\"input_tokens\":2}}'\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr(CodexHarnessFactory, "executable", staticmethod(lambda env_vals: str(fake)))
    harness = CodexHarnessFactory.getHarness(cfg)
    product = CodexContext(None, (), "hello", (), cfg.env.workspace)
    emitted = []
    assert harness.run(Execution(cfg), product, emitted.append) == Status.SUCCEEDED
    assert product.thread_id == "01234567-89ab-cdef-0123-456789abcdef"
    assert [event["type"] for event in product.events] == ["agent_message", "turn.completed"]
    assert not list((cfg.env.home_cache / "codex").iterdir())


@pytest.mark.integration
def test_public_agent_codex_loopback_projects_provider_and_persist(tmp_path, monkeypatch):
    if shutil.which("codex") is None:
        pytest.skip("codex CLI is not installed")
    ResponsesChainHandler.requests = []
    ResponsesChainHandler.force_tool = False
    ResponsesChainHandler.answer = "loopback answer"
    ResponsesChainHandler.workdir = None
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResponsesChainHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rig_home = tmp_path / "h"
        (rig_home / "cache").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", rig_home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", rig_home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", rig_home / "cache")
        spec, model = provider()
        spec = ProviderSpec(spec.name, spec.api_format, f"http://127.0.0.1:{server.server_port}", spec.api_key,
                            spec.models, spec.headers)
        builder = (AgentConfigBuilder().env.workspace(tmp_path)
                   .harness.name("codex").harness.options({"sandbox": "read-only", "search": False})
                   .provider.provider(spec).provider.model(model))
        context = AgentContext(persist=PersistContext(system="loopback system", instructions=["extra instruction"]))
        with Agent(builder) as agent:
            result = agent.run(context, "hello")
        assert result.status == Status.SUCCEEDED
        assert any(isinstance(turn, Answer) and turn.content == "loopback answer" for turn in context.turns)
        assert context.persist.system == "loopback system"
        assert ResponsesChainHandler.requests
        body = ResponsesChainHandler.requests[0][2]
        assert body["model"] == model.name
        assert body.get("reasoning", {}).get("effort") == model.effort
        assert any("extra instruction" in str(message) for message in body.get("input", []))
    finally:
        shutil.rmtree(rig_home, ignore_errors=True)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _real_responses_agent(tmp_path, server, *, rig_home=None, sandbox="danger-full-access", persist=None, paths=(), clits=()):
    rig_home = tmp_path / "h" if rig_home is None else Path(rig_home)
    (rig_home / "cache").mkdir(parents=True, exist_ok=True)
    workspace = tmp_path / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    spec, model = provider()
    spec = ProviderSpec(spec.name, spec.api_format, f"http://127.0.0.1:{server.server_port}", spec.api_key,
                        spec.models, {"X-Loopback": "codex-test"})
    builder = (AgentConfigBuilder().env.workspace(workspace).env.paths(paths or ((workspace, True),))
               .harness.name("codex").harness.options({"sandbox": sandbox, "search": False})
               .provider.provider(spec).provider.model(model))
    for tool in clits:
        builder.clits.add(tool)
    return builder, rig_home, model


@pytest.mark.integration
def test_real_public_agent_codex_full_responses_chain(tmp_path, monkeypatch):
    if shutil.which("codex") is None:
        pytest.skip("codex CLI is not installed")
    ResponsesChainHandler.requests = []
    ResponsesChainHandler.force_tool = True
    ResponsesChainHandler.command = "printf chain-command; exit 1"
    ResponsesChainHandler.answer = "chain answer"
    ResponsesChainHandler.workdir = str(tmp_path)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResponsesChainHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rig_home = tmp_path / "h"
        (rig_home / "cache").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", rig_home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", rig_home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", rig_home / "cache")
        skill = ("skill cue", "skill body")
        persist = PersistContext(system="caller system", instructions=["caller instruction"],
                                 skills={"loopback": skill})
        spec, model = provider()
        spec = ProviderSpec(spec.name, spec.api_format, f"http://127.0.0.1:{server.server_port}", spec.api_key,
                            spec.models, {"X-Loopback": "codex-test"})
        builder = (AgentConfigBuilder().env.workspace(tmp_path).env.paths(((tmp_path, True),))
                   .harness.name("codex").harness.options({"sandbox": "danger-full-access", "search": False})
                   .provider.provider(spec).provider.model(model))
        context = AgentContext(persist=persist)
        with Agent(builder) as agent:
            result = agent.run(context, "run the loopback command")
            assert result.status == Status.SUCCEEDED, (result.status, result.events, ResponsesChainHandler.requests)
        assert any(isinstance(turn, Reasoning) for turn in context.turns)
        assert any(isinstance(turn, BashToolCall) and turn.status == Status.FAILED and turn.exit_code == 1
                   for turn in context.turns), ([turn.toJson() for turn in context.turns if isinstance(turn, BashToolCall)], ResponsesChainHandler.requests)
        assert any(isinstance(turn, Answer) and turn.content == "chain answer" for turn in context.turns)
        assert context.persist.system == "caller system"
        assert len(ResponsesChainHandler.requests) >= 2
        path, headers, body = ResponsesChainHandler.requests[0]
        assert path == "/responses"
        assert body["stream"] is True
        assert headers["x-loopback"] == "codex-test"
        assert body["reasoning"]["effort"] == model.effort
        visible = json.dumps(body.get("input", ""), ensure_ascii=False)
        assert all(marker in visible for marker in ("caller system", "caller instruction", "skill cue", "skill body"))
        codex_root = rig_home / "cache" / "codex"
        assert not codex_root.exists() or not any(codex_root.rglob("sessions/*"))
        assert not list(codex_root.rglob("rollout-*.jsonl")) if codex_root.exists() else True
    finally:
        shutil.rmtree(rig_home, ignore_errors=True)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
def test_real_public_agent_codex_two_turn_resume_replays_failed_bash(tmp_path, monkeypatch):
    if shutil.which("codex") is None:
        pytest.skip("codex CLI is not installed")
    ResponsesChainHandler.requests = []
    ResponsesChainHandler.force_tool = True
    ResponsesChainHandler.command = "false"
    ResponsesChainHandler.workdir = None
    ResponsesChainHandler.answer = "second answer"
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResponsesChainHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rig_home = tmp_path / "rig-home"
        (rig_home / "cache").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", rig_home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", rig_home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", rig_home / "cache")
        builder, _, _ = _real_responses_agent(tmp_path, server, rig_home=rig_home, sandbox="danger-full-access")
        context = AgentContext()
        with Agent(builder) as agent:
            first = agent.run(context, "first")
            second = agent.run(context, "second")
        assert first.status == Status.SUCCEEDED
        assert second.status == Status.SUCCEEDED, (second.status, second.events, [turn.toJson() for turn in context.turns], ResponsesChainHandler.requests)
        assert any(isinstance(turn, BashToolCall) and turn.status == Status.FAILED and turn.exit_code != 0
                   for turn in first.getTurns())
        assert any(isinstance(turn, Answer) and turn.content == "second answer" for turn in second.getTurns())
        assert len(ResponsesChainHandler.requests) >= 3
        assert "function_call_output" in json.dumps(ResponsesChainHandler.requests[1][2].get("input", ""))
        assert not list((rig_home / "cache" / "codex").rglob("rollout-*.jsonl"))
    finally:
        shutil.rmtree(rig_home, ignore_errors=True)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
def test_real_public_agent_codex_fork_uses_second_agent_cache(tmp_path, monkeypatch):
    if shutil.which("codex") is None:
        pytest.skip("codex CLI is not installed")
    ResponsesChainHandler.requests = []
    ResponsesChainHandler.force_tool = False
    ResponsesChainHandler.answer = "fork answer"
    ResponsesChainHandler.workdir = None
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResponsesChainHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        first_home = tmp_path / "a"
        second_home = tmp_path / "b"
        (first_home / "cache").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", first_home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", first_home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", first_home / "cache")
        builder, _, _ = _real_responses_agent(tmp_path / "first", server, rig_home=first_home)
        original = AgentContext()
        with Agent(builder) as first_agent:
            first = first_agent.run(original, "original")
            fork = original.fork()
        (second_home / "cache").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", second_home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", second_home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", second_home / "cache")
        builder, _, _ = _real_responses_agent(tmp_path / "second", server, rig_home=second_home)
        with Agent(builder) as second_agent:
            second = second_agent.run(fork, "forked")
        assert first.status == Status.SUCCEEDED and second.status == Status.SUCCEEDED
        assert any(isinstance(turn, Answer) and turn.content == "fork answer" for turn in original.turns)
        assert any(isinstance(turn, Answer) and turn.content == "fork answer" for turn in fork.turns)
        assert original.id != fork.id
        assert len(original.turns) == 2 and len(fork.turns) == 4
        assert ResponsesChainHandler.requests[0][2].get("input")
        assert any("forked" in json.dumps(request[2].get("input", "")) for request in ResponsesChainHandler.requests[1:])
    finally:
        shutil.rmtree(tmp_path / "a", ignore_errors=True)
        shutil.rmtree(tmp_path / "b", ignore_errors=True)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
def test_real_public_agent_codex_cli_tool_chain(tmp_path, monkeypatch):
    if shutil.which("codex") is None:
        pytest.skip("codex CLI is not installed")
    ResponsesChainHandler.requests = []
    ResponsesChainHandler.force_tool = True
    ResponsesChainHandler.command = "AGENTRIG_TOOL loopback_tool --file request.json"
    ResponsesChainHandler.workdir = None
    ResponsesChainHandler.answer = "tool answer"
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResponsesChainHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    request_file = tmp_path / "workspace" / "request.json"
    try:
        monkeypatch.setattr("agentrig.utils.configbuilder.secrets.token_hex", lambda _: "x")
        rig_home = tmp_path / "h"
        (rig_home / "cache").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", rig_home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", rig_home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", rig_home / "cache")
        builder, _, _ = _real_responses_agent(tmp_path, server, rig_home=rig_home,
                                              sandbox="danger-full-access", clits=(LoopbackCli,))
        request_file.write_text('{"value":"from-codex"}\n', encoding="utf-8")
        assert request_file.is_file()
        with Agent(builder) as agent:
            result = agent.run(AgentContext(), "use the loopback tool")
            record = LoopbackCli.fetch(result)
        assert result.status == Status.SUCCEEDED, (result.status, result.events, record.errors, ResponsesChainHandler.requests)
        assert record.status == Status.SUCCEEDED
        assert record.answers == [{"value": "from-codex"}]
        assert not (tmp_path / "workspace" / ".agentrig-codex-tool").exists()
        assert any(isinstance(turn, Answer) and turn.content == "tool answer" for turn in result.getTurns())
    finally:
        request_file.unlink(missing_ok=True)
        shutil.rmtree(rig_home, ignore_errors=True)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.integration
def test_real_public_agent_codex_bwrap_sandbox_loopback(tmp_path, monkeypatch):
    if shutil.which("codex") is None:
        pytest.skip("codex CLI is not installed")
    if shutil.which("bwrap") is None:
        pytest.skip("bwrap is not installed")
    if subprocess.run(["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "true"],
                      capture_output=True, timeout=5).returncode != 0:
        pytest.skip("bwrap user namespace is unavailable")
    ResponsesChainHandler.requests = []
    ResponsesChainHandler.force_tool = True
    ResponsesChainHandler.command = "printf sandbox-command; exit 1"
    ResponsesChainHandler.workdir = str(tmp_path / "workspace")
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResponsesChainHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rig_home = tmp_path / "h"
        (rig_home / "cache").mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", rig_home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", rig_home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", rig_home / "cache")
        builder, _, _ = _real_responses_agent(
            tmp_path, server, rig_home=rig_home, sandbox="workspace-write",
            paths=((tmp_path / "workspace", True), (Path("/bin"), False), (Path("/usr/bin"), False)),
        )
        builder.env.mode("sandbox").env.env_vals({"PATH": os.environ["PATH"]})
        with Agent(builder) as agent:
            result = agent.run(AgentContext(), "sandbox command")
        assert result.status == Status.SUCCEEDED
        assert any(isinstance(turn, BashToolCall) and turn.status == Status.FAILED and turn.exit_code == 1
                   for turn in result.getTurns())
        assert ResponsesChainHandler.requests[0][1].get("x-loopback") == "codex-test"
    finally:
        shutil.rmtree(rig_home, ignore_errors=True)
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.unit
@pytest.mark.parametrize("usage,expected", [
    ({"input_tokens": 100, "cached_input_tokens": 60, "output_tokens": 25}, 125),
    ({"total_tokens": 200, "input_tokens": 100, "output_tokens": 25}, 200),
    (None, None),
    ({"input_tokens": True, "output_tokens": 5}, None),
])
def test_codex_record_extracts_turn_completed_usage(tmp_path, usage, expected):
    serializer = CodexSerializer()
    product = serializer.serialize(AgentContext(turns=[Prompt("hello")]), tmp_path)
    cfg = AgentConfigBuilder().env.workspace(tmp_path).provider.provider(
        ProviderSpec("openai", ApiFormat.OPENAI, "https://example.org/v1", "secret")
    ).provider.model(ModelSpec("openai", ApiFormat.OPENAI, "gpt-5")).harness.name("codex").build()
    try:
        harness = CodexHarnessFactory.getHarness(cfg)
        line = json.dumps({"type": "turn.completed", "usage": usage})
        harness._record(product, line, lambda *args, **kwargs: None)
        assert product.token_usage == expected
    finally:
        cfg.close()


@pytest.mark.unit
@pytest.mark.parametrize(("event_obj", "run_status", "expected"), [
    ({"type": "error", "message": "context_length_exceeded"}, Status.FAILED, Status.FAILED_CONTEXT_OVERFLOW),
    ({"type": "turn.failed", "error": {"code": "context_window_exceeded", "message": "too long"}}, Status.SUCCEEDED, Status.FAILED_CONTEXT_OVERFLOW),
    ({"type": "turn.failed", "error": {"message": "Your input exceeds the maximum context length"}}, Status.SUCCEEDED, Status.FAILED_CONTEXT_OVERFLOW),
    ({"type": "turn.failed", "error": {"code": "invalid_api_key", "message": "bad key"}}, Status.FAILED, Status.FAILED),
    ({"type": "error", "message": "network timeout"}, Status.FAILED, Status.FAILED),
])
def test_codex_maps_explicit_context_overflow_errors(tmp_path, monkeypatch, event_obj, run_status, expected):
    monkeypatch.setattr(CodexHarnessFactory, "executable", staticmethod(lambda env: Path("/bin/true")))
    cfg = AgentConfigBuilder().env.workspace(tmp_path).provider.provider(
        ProviderSpec("openai", ApiFormat.OPENAI, "https://example.org/v1", "secret")
    ).provider.model(ModelSpec("openai", ApiFormat.OPENAI, "gpt-5")).harness.name("codex").build()
    try:
        harness = CodexHarnessFactory.getHarness(cfg)
        product = CodexSerializer().serialize(AgentContext(turns=[Prompt("hello")]), tmp_path)

        class FakeExecution:
            def execute(self, argv, *, stdin=None, env=None, on_stdout=None):
                if on_stdout is not None:
                    on_stdout(json.dumps(event_obj))
                return type("R", (), {"status": run_status, "returncode": 1 if run_status != Status.SUCCEEDED else 0, "error": None, "stderr": ""})()

            def cancellationRequested(self):
                return False

        status = harness.run(FakeExecution(), product, lambda *args, **kwargs: None)
        assert status == expected
        assert status.desc and "stage=exec" in status.desc
    finally:
        cfg.close()


@pytest.mark.unit
def test_codex_exec_trace_survives_context_roundtrip(tmp_path):
    harness = CodexHarnessFactory.getHarness(config(tmp_path))
    product = CodexContext(None, (), "first", (), tmp_path)
    context = AgentContext(turns=[Prompt("first")])
    trace = Path(__file__).with_name("codex_0_179_0.jsonl")
    for line in trace.read_text(encoding="utf-8").splitlines():
        harness._record(product, line, lambda fragment: harness.serializer.deserialize(context, fragment))
    _, read, patch, failed, answer = context.turns
    assert isinstance(read, BashToolCall) and read.stdout == "old line\n"
    assert isinstance(patch, CustomToolCall) and patch.name == "file_change"
    assert patch.request == {} and patch.response["changes"] == [
        {"path": "/workspace/note.txt", "kind": "add"},
        {"path": "/workspace/source.txt", "kind": "update"},
    ]
    assert isinstance(failed, BashToolCall) and failed.exit_code == 1 and failed.status == Status.FAILED
    assert isinstance(answer, Answer) and answer.content == "DONE"
    context = AgentContext.fromJson(context.toJson())
    context.turns.append(Prompt("next"))
    rollout = harness.serializer.serialize(context, tmp_path).rollout
    call, output = (record["payload"] for record in rollout[3:5])
    assert call["call_id"] == output["call_id"] == patch.call_id
    assert json.loads(output["output"]) == patch.response


@pytest.mark.unit
def test_codex_progress_and_failed_mcp_result(tmp_path):
    harness = CodexHarnessFactory.getHarness(config(tmp_path))
    product = CodexContext(None, (), "first", (), tmp_path)
    item = {"id": "m", "type": "mcp_tool_call", "server": "local", "tool": "inspect",
            "arguments": {"path": "a"}, "error": {"message": "missing"}}
    emitted = []
    for kind in ("item.started", "item.updated", "item.failed"):
        harness._record(product, json.dumps({"type": kind, "item": item}), emitted.append)
    assert len(emitted) == 1
    _, (turn,) = harness.serializer.deserialize(AgentContext(), product)
    assert turn.status == Status.FAILED and turn.error == "missing"
    assert turn.request == {"server": "local", "tool": "inspect", "arguments": {"path": "a"}}
    with pytest.raises(ValueError):
        harness.serializer._eventTurn({"id": "bad", "type": "file_change", "status": "completed", "changes": [{}]})
