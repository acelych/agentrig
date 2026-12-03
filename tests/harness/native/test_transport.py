"""Integration of the HTTP worker with a local OpenAI-compatible server."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from agentrig.exec.execution import Execution
from agentrig.harness.native import NativeHarnessFactory
from agentrig.utils.config import AgentConfig, ApiFormat, EnvConfig, HarnessConfig, ModelSpec, ProviderConfig, ProviderSpec
from agentrig.utils.context import AgentContext, Prompt
from agentrig.utils.result import AgentResult

pytestmark = pytest.mark.integration


def test_real_worker_uses_bearer_and_returns_answer(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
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
    cfg = AgentConfig._create(harness=HarnessConfig("native"),
        provider_config=ProviderConfig({"p": ProviderSpec("p", ApiFormat.OPENAI_COMPATIBLE,
            f"http://127.0.0.1:{server.server_port}/v1", "secret")}),
        env=EnvConfig(tmp_path, home=tmp_path / "home",
                      home_contexts=tmp_path / "home" / "contexts",
                      home_cache=tmp_path / "home" / "cache"),
        model=ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m", ("high",), "high"))
    execution = Execution(cfg)
    try:
        context = AgentContext(turns=[Prompt("work")])
        result = NativeHarnessFactory.createHarness(cfg).run(
            execution, context, AgentResult(), on_turn=context.turns.append,
        )
        assert result.status == "succeeded" and result.text == "done"
        assert requests[0][0:3] == ("/v1/chat/completions", "Bearer secret", "agentrig/0.1.0")
        assert requests[0][3]["stream"] is False
        assert requests[0][3]["reasoning_effort"] == "high"
        assert context.turns[-1].content == "done"
    finally:
        execution.close()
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
    cfg = AgentConfig._create(harness=HarnessConfig("native"),
        provider_config=ProviderConfig({"p": ProviderSpec("p", ApiFormat.OPENAI_COMPATIBLE,
            f"http://127.0.0.1:{server.server_port}/v1", "secret")}),
        env=EnvConfig(tmp_path, home=tmp_path / "home",
                      home_contexts=tmp_path / "home" / "contexts",
                      home_cache=tmp_path / "home" / "cache"),
        model=ModelSpec("p", ApiFormat.OPENAI_COMPATIBLE, "m"))
    execution = Execution(cfg)
    try:
        result = NativeHarnessFactory.createHarness(cfg).run(
            execution, AgentContext(turns=[Prompt("work")]), AgentResult(),
        )
        assert result.status == "failed" and result.error
        assert requests == [("POST", "/v1/chat/completions", "Bearer secret")]
    finally:
        execution.close()
        server.shutdown()
        server.server_close()
        thread.join()
