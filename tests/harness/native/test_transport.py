"""Integration of the HTTP worker with a local OpenAI-compatible server."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from agentrig import Json
from agentrig.exec.execution import Execution
from agentrig.harness.native import NativeHarnessFactory
from agentrig.utils.config import ApiFormat, ModelSpec, ProviderSpec
from agentrig.utils.configbuilder import AgentConfigBuilder
from agentrig.utils.context import AgentContext, Prompt
from agentrig.utils.result import AgentResult
from agentrig.utils.misc import Status

pytestmark = pytest.mark.integration


def nativeConfig(workspace, spec, model):
    builder = AgentConfigBuilder().env.workspace(workspace)
    builder.provider.provider(spec).provider.model(model)
    return builder.build()


def test_real_worker_uses_bearer_and_returns_answer(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = Json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
            requests.append((self.path, self.headers.get("Authorization"), self.headers.get("User-Agent"), payload))
            body = json.dumps({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "done"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    spec = ProviderSpec("p", ApiFormat.OPENAI_COMPATIBLE,
        f"http://127.0.0.1:{server.server_port}/v1", "secret")
    model = ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m", ("high",), "high")
    cfg = nativeConfig(tmp_path, spec, model)
    harness = NativeHarnessFactory.getHarness(cfg)
    execution = Execution(cfg)
    try:
        prompt = Prompt("work")
        context = AgentContext(turns=[prompt])
        result = AgentResult()
        status = harness(execution, context, result)
        assert status is Status.SUCCEEDED
        (path, authorization, user_agent, payload), = requests
        assert (path, authorization) == ("/v1/chat/completions", "Bearer secret")
        assert user_agent.startswith("agentrig/")
        assert payload["stream"] is False and payload["reasoning_effort"] == "high"
        assert payload["messages"] == [{"role": "user", "content": "work"}]
        current, answer = result.getTurns()
        assert len(context.turns) == 2 and context.turns[0] is current is prompt
        assert context.turns[1] is answer and answer.content == "done"
    finally:
        harness.close()
        execution.close()
        cfg.close()
        server.shutdown()
        server.server_close()
        thread.join()


def test_real_worker_does_not_follow_redirects(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(("POST", self.path, self.headers.get("Authorization")))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/redirected")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            requests.append(("GET", self.path, self.headers.get("Authorization")))
            self.send_response(500)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    spec = ProviderSpec("p", ApiFormat.OPENAI_COMPATIBLE,
        f"http://127.0.0.1:{server.server_port}/v1", "secret")
    model = ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m")
    cfg = nativeConfig(tmp_path, spec, model)
    harness = NativeHarnessFactory.getHarness(cfg)
    execution = Execution(cfg)
    try:
        status = harness(
            execution, AgentContext(turns=[Prompt("work")]), AgentResult(),
        )
        assert status is Status.FAILED
        assert requests == [("POST", "/v1/chat/completions", "Bearer secret")]
    finally:
        harness.close()
        execution.close()
        cfg.close()
        server.shutdown()
        server.server_close()
        thread.join()


def test_real_worker_forwards_provider_custom_headers(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append((
                self.path,
                self.headers.get("Authorization"),
                self.headers.get("x-api-vkey"),
                self.headers.get("X-Tenant"),
            ))
            body = json.dumps({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    spec = ProviderSpec(
        "cannbot",
        ApiFormat.OPENAI_COMPATIBLE,
        f"http://127.0.0.1:{server.server_port}/v1",
        "jwt-secret",
        (),
        {"x-api-vkey": "vk-secret", "X-Tenant": "team-a"},
    )
    model = ModelSpec("cannbot", ApiFormat.OPENAI_COMPATIBLE, "m")
    cfg = nativeConfig(tmp_path, spec, model)
    harness = NativeHarnessFactory.getHarness(cfg)
    execution = Execution(cfg)
    try:
        status = harness(execution, AgentContext(turns=[Prompt("work")]), AgentResult())
        assert status is Status.SUCCEEDED
        assert requests == [("/v1/chat/completions", "Bearer jwt-secret", "vk-secret", "team-a")]
    finally:
        harness.close()
        execution.close()
        cfg.close()
        server.shutdown()
        server.server_close()
        thread.join()


def test_real_worker_passes_through_http_413_context_overflow(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({
                "error": {
                    "code": "context_length_exceeded",
                    "message": "Request payload exceeds the maximum context length",
                }
            }).encode()
            self.send_response(413)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    spec = ProviderSpec("p", ApiFormat.OPENAI_COMPATIBLE,
        f"http://127.0.0.1:{server.server_port}/v1", "secret")
    model = ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m")
    cfg = nativeConfig(tmp_path, spec, model)
    harness = NativeHarnessFactory.getHarness(cfg)
    execution = Execution(cfg)
    try:
        status = harness(execution, AgentContext(turns=[Prompt("work")]), AgentResult())
        assert status is Status.FAILED_CONTEXT_OVERFLOW
    finally:
        harness.close()
        execution.close()
        cfg.close()
        server.shutdown()
        server.server_close()
        thread.join()
