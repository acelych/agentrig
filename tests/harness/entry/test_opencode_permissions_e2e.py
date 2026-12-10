"""Exercise OpenCode's native permission evaluator with a loopback model."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import shutil
import subprocess
from threading import Thread

import pytest

from agentrig import Json
from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, ApiFormat, EnvConfigBuilder, ModelSpec, ProviderSpec, Status,
)


pytestmark = [pytest.mark.e2e, pytest.mark.fake_model]


@pytest.mark.parametrize("policy", ["auto", "selected-agent-deny", "global-trailing-deny", "nested-trailing-deny"])
def test_opencode_session_permission_behavior(tmp_path, monkeypatch, policy):
    if shutil.which("opencode") is None:
        pytest.skip("OpenCode 1.19.4 is required")
    for key in tuple(os.environ):
        if key.startswith("OPENCODE_"):
            monkeypatch.delenv(key)
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(key, str(tmp_path / key.lower()))
    monkeypatch.setenv("OPENCODE_DISABLE_MODELS_FETCH", "true")
    monkeypatch.setenv("OPENCODE_DISABLE_AUTOUPDATE", "true")
    monkeypatch.setenv("OPENCODE_DISABLE_PROJECT_CONFIG", "true")
    monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "opencode.db"))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("SHELL", "/bin/sh")
    if subprocess.check_output(["opencode", "--version"], text=True, timeout=10).strip() != "1.19.4":
        pytest.skip("This behavior is verified against OpenCode 1.19.4")
    rig_home = tmp_path / "rig-home"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", rig_home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", rig_home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", rig_home / "cache")

    allowed, blocked = "printf allowed > allowed.txt", "printf blocked > blocked.txt"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    sample = workspace / "sample.txt"
    sample.write_text("workspace read succeeded", encoding="utf-8")
    config = tmp_path / "opencode.json"
    native = {
        "default_agent": "review",
        "permission": {"*": "ask", "bash": {"*": "ask", blocked: "deny"}, "webfetch": "deny"},
        "agent": {
            "review": {"permission": {
                "*": "allow", "bash": {"*": "allow"}, "webfetch": "allow", "read": "ask",
                "ba?h": {"*": "ask", blocked: "allow"}, "q*": "allow", "web*": "allow",
            }},
            "inspector": {"mode": "subagent", "permission": {"read": "ask", "question": "allow"}},
        },
    }
    if policy == "auto":
        runtime_config = tmp_path / "runtime-opencode.json"
        runtime_config.write_text(json.dumps(native), encoding="utf-8")
        native["agent"] = {"review": {}, "inspector": native["agent"]["inspector"]}
    elif policy == "selected-agent-deny":
        native["permission"] = {"bash": "ask", "*": "ask"}
        native["agent"] = {"review": {"permission": {"bash": "deny"}},
                           "inspector": {"mode": "subagent", "permission": {"read": "deny"}}}
    config.write_text(json.dumps(native), encoding="utf-8")
    monkeypatch.setenv("OPENCODE_CONFIG", str(config))

    requests = []
    child_prompt = "Read the workspace sample for the child probe."

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            request = Json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
            child = any(child_prompt in json.dumps(message["content"]) for message in request["messages"]
                        if message["role"] == "user")
            requests.append((child, request))
            reports = [message for message in request["messages"] if message["role"] == "tool"]
            if policy != "auto" or reports:
                delta, finish = {"content": "Child finished" if child else "Done"}, "stop"
            else:
                calls = (("child-read", "read", {"filePath": str(sample)}),) if child else (
                    ("allowed", "bash", {"command": allowed}),
                    ("blocked", "bash", {"command": blocked}),
                    ("read", "read", {"filePath": str(sample)}),
                    ("child-task", "task", {
                        "description": "Read the child sample", "prompt": child_prompt, "subagent_type": "inspector",
                    }),
                )
                delta, finish = {"tool_calls": [
                    {"index": index, "id": call_id, "type": "function", "function": {
                        "name": name, "arguments": json.dumps(arguments),
                    }} for index, (call_id, name, arguments) in enumerate(calls)
                ]}, "tool_calls"
            chunks = [{"role": "assistant", **delta}, {}]
            body = "".join("data: " + json.dumps({
                "id": "response", "object": "chat.completion.chunk", "created": 1, "model": "local-model",
                "choices": [{"index": 0, "delta": item, "finish_reason": end}],
            }) + "\n\n" for item, end in zip(chunks, (None, finish))) + "data: [DONE]\n\n"
            content = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            api_format = ApiFormat.OPENAI_COMPATIBLE
            spec = ProviderSpec("local", api_format, f"http://127.0.0.1:{server.server_port}/v1", "test-key")
            saved = AgentConfigBuilder().harness.name("opencode").provider.providers([spec])
            saved.provider.model(ModelSpec("local", api_format, "local-model")).writeHomeConfig()
            builder = AgentConfigBuilder.default().env.workspace(workspace)
            if policy == "auto":
                builder.env.env_vals({"OPENCODE_CONFIG": str(runtime_config)})
            if policy == "global-trailing-deny":
                builder.harness.options({"agent": "review", "permissions": {"read": "allow", "*": "deny"}})
            elif policy == "nested-trailing-deny":
                builder.harness.options({"agent": "review", "permissions": {
                    "*": "allow", "bash": {allowed: "allow", "*": "deny"},
                }})
            context = AgentContext()
            with Agent(builder) as agent:
                result = agent.run(context, "Run the main and child permission probes.")
        finally:
            server.shutdown()
            thread.join()

    assert result.status is Status.SUCCEEDED, result.error
    if policy != "auto":
        assert requests
        tool_lists = [{item["function"]["name"] for item in request.get("tools", [])}
                      for _, request in requests]
        assert all("question" not in tools and "bash" not in tools for tools in tool_lists)
        assert ("read" in tool_lists[0]) == (policy != "global-trailing-deny")
        return
    for child in (False, True):
        tool_lists = [{item["function"]["name"] for item in request["tools"]}
                      for in_child, request in requests if in_child == child and request.get("tools")]
        assert tool_lists and "read" in tool_lists[0]
        assert all({"question", "webfetch"}.isdisjoint(tools) for tools in tool_lists)
        if not child:
            assert {"bash", "task"} <= tool_lists[0]
    assert (workspace / "allowed.txt").read_text(encoding="utf-8") == "allowed"
    assert not (workspace / "blocked.txt").exists()
    feedback = {message["tool_call_id"]: message["content"] for _, request in requests
                for message in request["messages"] if message["role"] == "tool"}
    assert feedback.keys() == {"allowed", "blocked", "read", "child-task", "child-read"}
    assert all("workspace read succeeded" in feedback[key] for key in ("read", "child-read"))
    assert "Child finished" in feedback["child-task"]
