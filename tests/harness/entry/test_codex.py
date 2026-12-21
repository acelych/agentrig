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

from agentrig import File, AgentContext, Answer, BashToolCall, Compaction, CustomToolCall, PersistContext, Prompt, Reasoning, ReasoningState
from agentrig.harness.entry.codex import CodexContext, CodexHarnessFactory, CodexSerializer
from agentrig.utils.config import AgentConfig, ApiFormat, EnvConfig, HarnessConfig, ModelSpec, ProviderConfig, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder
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


class ResponsesProbeHandler(http.server.BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        size = int(self.headers.get("Content-Length", "0"))
        self.__class__.requests.append((self.path, json.loads(self.rfile.read(size))))
        item = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "loopback answer"}]}
        events = [
            {"type": "response.output_item.done", "item": item},
            {"type": "response.completed", "response": {"id": "resp-loopback"}},
        ]
        body = "".join(f"data: {json.dumps(event)}\n\n" for event in events).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        return


@pytest.mark.unit
def test_factory_options_and_command_permission(tmp_path, monkeypatch):
    spec, model = provider()
    builder = AgentConfigBuilder().harness.name("codex")
    builder.provider.provider(spec).provider.model(model)
    monkeypatch.setattr("agentrig.harness.entry.codex.runtime.shutil.which", lambda name, path=None: "/usr/bin/codex")
    CodexHarnessFactory.setCfgBuilderOptions(builder)
    assert builder.harness.options() == {"sandbox": "read-only", "search": False}
    assert not CodexHarnessFactory.canExecuteCommands(builder)
    builder.harness.options({"sandbox": "workspace-write"})
    assert CodexHarnessFactory.canExecuteCommands(builder)
    builder.harness.options({"sandbox": "danger-full-access"})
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
                           turns=[Prompt(["old", {"one"}]), Answer("done"), Prompt(["next", image])])
    product = serializer.serialize(context, tmp_path)
    assert product.prompt == "next"
    assert product.files == (File(image),)
    assert product.thread_id is not None
    assert product.rollout[0]["payload"]["role"] == "user"
    assert [record["ordinal"] for record in product.rollout] == list(range(1, len(product.rollout) + 1))
    assert product.system == "base\n\nextra\n\nSkill one\ncue\nbody"
    assert serializer.tokenUsage(product, "tokens") is None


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


@pytest.mark.integration
def test_real_codex_cli_responses_loopback(tmp_path):
    executable = shutil.which("codex")
    if executable is None:
        pytest.skip("codex CLI is not installed")
    ResponsesProbeHandler.requests = []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ResponsesProbeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        codex_home = tmp_path / "codex-home"
        codex_home.mkdir()
        (codex_home / "config.toml").write_text(
            "model = \"loopback-model\"\n"
            "model_provider = \"loopback\"\n"
            "approval_policy = \"never\"\n"
            "sandbox_mode = \"read-only\"\n"
            "[model_providers.loopback]\n"
            "name = \"loopback\"\n"
            f"base_url = \"http://127.0.0.1:{server.server_port}\"\n"
            "env_key = \"LOOPBACK_KEY\"\n"
            "wire_api = \"responses\"\n",
            encoding="utf-8",
        )
        environment = os.environ | {"CODEX_HOME": str(codex_home), "LOOPBACK_KEY": "local-only"}
        result = subprocess.run(
            [executable, "exec", "--ephemeral", "--json", "--skip-git-repo-check", "hello"],
            cwd=tmp_path, env=environment, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=15,
        )
        assert result.returncode == 0
        records = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        assert records[0]["type"] == "thread.started"
        assert any(record.get("item", {}).get("type") == "agent_message" for record in records if record["type"] == "item.completed")
        assert records[-1]["type"] == "turn.completed"
        assert ResponsesProbeHandler.requests and ResponsesProbeHandler.requests[0][0] == "/responses"
        assert ResponsesProbeHandler.requests[0][1]["stream"] is True
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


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
    with pytest.raises(NotImplementedError):
        serializer.serialize(AgentContext(turns=[Prompt("old"), BashToolCall("c", Status.FAILED, "echo", "", "", exit_code=1, error="failed"), Prompt("next")]), tmp_path)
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
            instruction = Path(kwargs["env"]["CODEX_HOME"]) / "model-instructions.md"
            seen["instruction"] = instruction.read_text(encoding="utf-8")
            callback = kwargs["on_stdout"]
            callback(json.dumps({"type": "thread.started", "thread_id": "01234567-89ab-cdef-0123-456789abcdef"}))
            callback(json.dumps({"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "ok"}}))
            callback(json.dumps({"type": "turn.completed"}))
            return SimpleNamespace(status=Status.SUCCEEDED)

    monkeypatch.setattr("agentrig.harness.entry.codex.runtime.shutil.which", lambda name, path=None: "/usr/bin/codex")
    product = CodexContext("guide", (), "prompt", (File(image),), cfg.env.workspace)
    assert harness.run(Execution(), product, lambda _: None) is Status.SUCCEEDED
    assert seen["argv"].index("-i") < len(seen["argv"]) - 1
    assert seen["argv"][seen["argv"].index("-i") + 1] == str(image.resolve())
    assert seen["argv"][-1] == "prompt"
    assert seen["stdin"] == ""
    assert seen["instruction"] == "guide\n"


@pytest.mark.unit
def test_config_projects_provider_policy_search_headers_and_instruction_file(tmp_path):
    spec, model = provider()
    cfg = config(tmp_path, spec=spec, model=model)
    cfg.harness.options = {"sandbox": "read-only", "search": True, "profile": "local"}
    harness = CodexHarnessFactory.getHarness(cfg)
    run_dir = tmp_path / "run-config"
    run_dir.mkdir()
    product = CodexContext("system guidance", (), "hello", (), cfg.env.workspace)
    harness._config(product, run_dir)
    config_text = (run_dir / "config.toml").read_text(encoding="utf-8")
    assert 'approval_policy = "never"' in config_text
    assert 'sandbox_mode = "read-only"' in config_text
    assert 'web_search = "live"' in config_text
    assert 'base_url = "http://127.0.0.1:1"' in config_text
    assert 'wire_api = "responses"' in config_text
    assert 'http_headers = {"X-Test": "ok"}' in config_text
    assert "secret" not in config_text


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
        {"type": "item.completed", "item": {"id": "r", "type": "reasoning", "text": "thinking"}},
        {"type": "item.completed", "item": {"id": "b", "type": "command_execution", "command": "echo hi", "aggregated_output": "hi\n", "exit_code": 0, "status": "completed"}},
        {"type": "item.completed", "item": {"id": "a", "type": "agent_message", "text": "answer"}},
        {"type": "turn.completed", "usage": {"input_tokens": 1}},
    ]

    class Execution:
        def cancellationRequested(self):
            return False

        def execute(self, argv, **kwargs):
            for line in lines:
                kwargs["on_stdout"](json.dumps(line))
            return SimpleNamespace(status=Status.SUCCEEDED)

    monkeypatch.setattr("agentrig.harness.entry.codex.runtime.shutil.which", lambda name, path=None: "/usr/bin/codex")
    product = CodexContext(None, (), "hello", (), cfg.env.workspace)
    emitted = []
    assert harness.run(Execution(), product, emitted.append) is Status.SUCCEEDED
    assert [event["type"] for event in product.events] == ["reasoning", "command_execution", "agent_message", "turn.completed"]
    assert product.events[0]["text"] == "thinking"
    assert not list(owned.iterdir())


@pytest.mark.unit
def test_malformed_and_cancelled_results_fail_closed(tmp_path, monkeypatch):
    spec, model = provider()
    owned = tmp_path / "owned"
    owned.mkdir()
    cfg = config(tmp_path, owned=owned, spec=spec, model=model)
    harness = CodexHarnessFactory.getHarness(cfg)
    monkeypatch.setattr("agentrig.harness.entry.codex.runtime.shutil.which", lambda name, path=None: "/usr/bin/codex")

    class Execution:
        def cancellationRequested(self):
            return True

        def execute(self, argv, **kwargs):
            return SimpleNamespace(status=Status.CANCELLED)

    assert harness.run(Execution(), CodexContext(None, (), "hello", (), cfg.env.workspace), lambda _: None) is Status.CANCELLED


@pytest.mark.integration
def test_fake_model_cli_integration(tmp_path, monkeypatch):
    spec, model = provider()
    cfg = config(tmp_path, spec=spec, model=model)
    fake = tmp_path / "codex"
    fake.write_text("#!/bin/sh\n"
                    "printf '%s\\n' '{\"type\":\"thread.started\",\"thread_id\":\"01234567-89ab-cdef-0123-456789abcdef\"}'\n"
                    "printf '%s\\n' '{\"type\":\"item.completed\",\"item\":{\"id\":\"answer\",\"type\":\"agent_message\",\"text\":\"fake answer\"}}'\n"
                    "printf '%s\\n' '{\"type\":\"turn.completed\",\"usage\":{\"input_tokens\":2}}'\n", encoding="utf-8")
    fake.chmod(0o755)
    monkeypatch.setattr("agentrig.harness.entry.codex.runtime.shutil.which", lambda name, path=None: str(fake))
    harness = CodexHarnessFactory.getHarness(cfg)
    product = CodexContext(None, (), "hello", (), cfg.env.workspace)
    emitted = []
    assert harness.run(Execution(cfg), product, emitted.append) is Status.SUCCEEDED
    assert product.thread_id == "01234567-89ab-cdef-0123-456789abcdef"
    assert [event["type"] for event in product.events] == ["agent_message", "turn.completed"]
    assert not list((cfg.env.home_cache / "codex").iterdir())
