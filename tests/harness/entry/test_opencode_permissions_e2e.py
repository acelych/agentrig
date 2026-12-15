"""Exercise OpenCode's native permission evaluator with a loopback model."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from contextlib import contextmanager
import shutil
import subprocess
from threading import Thread

import pytest

from agentrig import Json
from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, AgentEvent, Answer, ApiFormat, Compaction, CustomToolCall,
    EnvConfigBuilder, ModelSpec, Prompt, ProviderSpec, Status, SubagentToolCall, ToolDesc,
)


pytestmark = [pytest.mark.e2e, pytest.mark.fake_model]


@pytest.fixture
def localOpenCode(tmp_path, monkeypatch):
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
    if subprocess.check_output(["opencode", "--version"], text=True, timeout=10).strip() not in {"1.19.4", "1.19.5"}:
        pytest.skip("This behavior is verified against OpenCode 1.19.4 and 1.19.5")
    rig_home = tmp_path / "rig-home"
    monkeypatch.setattr(EnvConfigBuilder, "HOME", rig_home)
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", rig_home / "contexts")
    monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", rig_home / "cache")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


class LocalModelHandler(BaseHTTPRequestHandler):
    def readRequest(self):
        return Json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))

    def reply(self, delta, finish="stop", prompt_tokens=100):
        chunks = [{"role": "assistant", **delta}, {}, {}]
        body = "".join("data: " + json.dumps({
            "id": "response", "object": "chat.completion.chunk", "created": 1, "model": "local-model",
            "choices": [{"index": 0, "delta": item, "finish_reason": end}] if i < 2 else [],
            **({"usage": {"prompt_tokens": prompt_tokens, "completion_tokens": 10,
                          "total_tokens": prompt_tokens + 10}} if i == 2 else {}),
        }) + "\n\n" for i, (item, end) in enumerate(zip(chunks, (None, finish, None)))) + "data: [DONE]\n\n"
        content = body.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, *args):
        pass


@contextmanager
def localModel(handler):
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield ProviderSpec("local", ApiFormat.OPENAI_COMPATIBLE,
                               f"http://127.0.0.1:{server.server_port}/v1", "test-key")
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("policy", ["auto", "selected-agent-deny", "global-trailing-deny", "nested-trailing-deny"])
def test_opencode_session_permission_behavior(tmp_path, monkeypatch, policy, localOpenCode):

    allowed, blocked = "printf allowed > allowed.txt", "printf blocked > blocked.txt"
    workspace = localOpenCode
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
    declaration = ToolDesc("webfetch", "opencode-declaration-probe-62f4")
    guidance = "opencode-guidance-probe-b785"

    class Handler(LocalModelHandler):
        def do_POST(self):
            request = self.readRequest()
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
            self.reply(delta, finish)

    with localModel(Handler) as spec:
        saved = AgentConfigBuilder().harness.name("opencode").provider.providers([spec])
        saved.provider.model(ModelSpec("local", spec.api_format, "local-model")).writeHomeConfig()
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
        if policy == "auto":
            context.persist.tools.append(declaration)
            context.persist.instructions.append(guidance)
        with Agent(builder) as agent:
            result = agent.run(context, "Run the main and child permission probes.")

    assert result.status is Status.SUCCEEDED, result.events
    main_turns = result.getTurns()
    assert all(turn is stored for turn, stored in zip(main_turns, context.turns, strict=True))
    if policy != "auto":
        assert requests
        tool_lists = [{item["function"]["name"] for item in request.get("tools", [])}
                      for _, request in requests]
        assert all("question" not in tools and "bash" not in tools for tools in tool_lists)
        assert ("read" in tool_lists[0]) == (policy != "global-trailing-deny")
        return
    first_main = next(request for child, request in requests if not child)
    visible = json.dumps([message["content"] for message in first_main["messages"]])
    assert all(marker in visible for marker in (declaration.name, declaration.description, guidance))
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
    task, = [turn for turn in main_turns if isinstance(turn, SubagentToolCall)]
    child = result.subagent_ctxs[task.session_id]
    assert not hasattr(task, "context") and child.id != task.session_id
    assert [turn.content for turn in child.turns if isinstance(turn, Prompt)] == [child_prompt]
    assert [turn.content for turn in child.turns if isinstance(turn, Answer)] == ["Child finished"]
    delivered = result.getTurns(task.session_id)
    assert all(turn is stored for turn, stored in zip(delivered, child.turns, strict=True))
    events = list(result.getEventIter())
    child_events = [event for event in events if event.session_id == task.session_id]
    assert child_events[0] == AgentEvent(Status.RUNNING, session_id=task.session_id)
    for event, turn in zip(child_events[1:-1], delivered, strict=True):
        assert event.status is Status.UPDATED and event.turn is turn
    assert child_events[-1] == AgentEvent(Status.SUCCEEDED, session_id=task.session_id)
    assert events[-1] == AgentEvent(Status.SUCCEEDED)


def test_opencode_auto_compaction_replays_retained_history(localOpenCode):
    old_file = localOpenCode / "old.txt"
    old_file.write_text("Old attachment contents", encoding="utf-8")
    old_prompt, old_answer = Prompt("Old prefix prompt", [old_file]), Answer("Old prefix answer")
    first_prompt = 'Retain this "quoted" prompt.\nAnd keep this line.'
    second_prompt = "This is the next explicit user request."
    third_prompt = "This is the third explicit user request."
    summary_text = "Summary of the removed prefix."
    first_answer, second_answer = "Actual answer after compacting.", "Actual answer on replay."
    second_summary, third_answer = "Second compacted summary.", "Actual answer on third run."
    requests = []

    class Handler(LocalModelHandler):
        def do_POST(self):
            request = self.readRequest()
            messages = [message for message in request["messages"] if message["role"] != "system"]
            requests.append(messages)
            if len(requests) in (1, 4):
                self.reply({"tool_calls": [{"index": 0, "id": f"read-tail-{len(requests)}", "type": "function",
                            "function": {"name": "read", "arguments": json.dumps({"filePath": str(sample)})}}]},
                           "tool_calls", prompt_tokens=7900)
            else:
                self.reply({"content": {2: summary_text, 3: first_answer, 5: second_summary,
                                         6: second_answer}.get(len(requests), third_answer)})

    sample = localOpenCode / "tail.txt"
    sample.write_text("Retained tool output", encoding="utf-8")
    context = AgentContext(turns=[old_prompt, old_answer])
    with localModel(Handler) as spec:
        builder = AgentConfigBuilder().harness.name("opencode").harness.options({"permissions": {"read": "allow"}})
        builder.env.workspace(localOpenCode).env.env_vals({"OPENCODE_CONFIG_CONTENT": json.dumps({
            "compaction": {"auto": True, "tail_turns": 1},
        })})
        builder.provider.providers([spec]).provider.model(ModelSpec(
            "local", spec.api_format, "local-model", context_window=8192, max_tokens=512,
        ))
        with Agent(builder) as agent:
            first = agent.run(context, first_prompt)
            assert first.status is Status.SUCCEEDED, (first.events, requests)
            assert [turn.content for turn in first.getTurns() if isinstance(turn, Answer)] == [first_answer], requests
            compaction, = [turn for turn in context.turns if isinstance(turn, Compaction)]
            assert compaction.content == summary_text
            assert compaction.replaces_through == old_answer.id and compaction.continuation
            old_file.unlink()
            old_tool = CustomToolCall("old-tool", Status.SUCCEEDED, "native", "old", {}, {}, None)
            context.turns.insert(1, old_tool)
            first_history = [turn.toJson() for turn in context.turns]
            second = agent.run(context, second_prompt)
            assert second.status is Status.SUCCEEDED, second.events
            assert [turn.content for turn in second.getTurns() if isinstance(turn, Answer)] == [second_answer]
            compacted = [turn for turn in context.turns if isinstance(turn, Compaction)]
            assert len(compacted) == 2 and compacted[1].content == second_summary
            assert compacted[1].replaces_through == first_history[-1]["id"]
            saved_turns = [turn.toJson() for turn in context.turns]
            storage = localOpenCode.parent / "saved-contexts"
            context.save(storage)
            context = AgentContext.load(context.id, storage)
            assert [turn.toJson() for turn in context.turns] == saved_turns
            third = agent.run(context, third_prompt)
            assert third.status is Status.SUCCEEDED, third.events
            assert [turn.content for turn in third.getTurns() if isinstance(turn, Answer)] == [third_answer]

    assert [turn.toJson() for turn in context.turns[:3]] == [turn.toJson() for turn in (old_prompt, old_tool, old_answer)]
    assert [turn.toJson() for turn in context.turns[:len(first_history)]] == first_history
    assert [turn.content for turn in context.turns if isinstance(turn, Prompt)] == [
        old_prompt.content, first_prompt, second_prompt, third_prompt,
    ]
    initial, summarizing, continued, replay, summarizing_again, continued_again, final_replay = requests
    initial_user = [message["content"] for message in initial if message["role"] == "user"]
    assert old_prompt.content in initial_user[0] and "Old attachment contents" in initial_user[0]
    assert initial_user[1:] == [first_prompt]
    assert old_answer.content in summarizing[-1]["content"]
    assert continued == replay[:-2]
    assert [(message["role"], message["content"]) for message in replay[-2:]] == [
        ("assistant", first_answer), ("user", second_prompt),
    ]
    assert [(message["role"], message["content"]) for message in continued
            if message["role"] in ("user", "assistant") and message.get("content")][-4:] == [
        ("user", "What did we do so far?"), ("assistant", summary_text),
        ("user", first_prompt), ("user", compaction.continuation),
    ]
    assert any(message["role"] == "tool" and "Retained tool output" in message["content"] for message in replay)
    assert "Old attachment contents" not in json.dumps(requests[2:])
    assert summary_text in summarizing_again[-1]["content"]
    assert continued_again == final_replay[:-2]
    assert [(message["role"], message["content"]) for message in final_replay[-2:]] == [
        ("assistant", second_answer), ("user", third_prompt),
    ]
    assert summary_text not in json.dumps(final_replay) and first_prompt not in json.dumps(final_replay)
    assert second_summary in json.dumps(final_replay)
