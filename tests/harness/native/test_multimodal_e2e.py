"""Exercise the public Native API against a local Chat Completions gateway."""

import json
from base64 import b64decode
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from agentrig import Agent, AgentConfigBuilder, AgentContext, ApiFormat, ModelSpec, ProviderSpec, Status
from tests.harness.media import png, pdf


pytestmark = [pytest.mark.e2e, pytest.mark.fake_model]


@pytest.fixture
def gateway(tmp_path):
    requests, replies = [], []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, payload))
            status, payload = replies.pop(0) if replies else (200, {
                "choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": "done"}}],
            })
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            api = ApiFormat.OPENAI_COMPATIBLE
            spec = ProviderSpec("local", api, f"http://127.0.0.1:{server.server_port}/v1", "fake-key")
            builder = AgentConfigBuilder().env.workspace(tmp_path).provider.provider(spec)
            builder.provider.model(ModelSpec("local", api, "fake-model"))
            yield builder, requests, replies
        finally:
            server.shutdown()
            worker.join()


def test_first_send_and_replay_use_current_attachment_bytes(gateway, tmp_path):
    builder, requests, _ = gateway
    image, document = tmp_path / "photo.jpg", tmp_path / "document.pdf"
    first = (png(b"\xff\x00\x00"), pdf(b"first"))
    second = (png(b"\x00\xff\x00"), pdf(b"second"))
    image.write_bytes(first[0])
    document.write_bytes(first[1])
    context = AgentContext()
    with Agent(builder) as agent:
        assert agent.run(context, ["before", image, "between", document, "after"]).status is Status.SUCCEEDED
    context.save(tmp_path)
    stored = context.toJson()
    assert stored["turns"][0]["content"] == [
        {"type": "text", "text": "before"}, {"type": "file", "path": str(image)},
        {"type": "text", "text": "between"}, {"type": "file", "path": str(document)},
        {"type": "text", "text": "after"},
    ]
    image.write_bytes(second[0])
    document.write_bytes(second[1])
    context = AgentContext.load(context.id, tmp_path)
    with Agent(builder) as agent:
        assert agent.arun(context, "follow-up").join().status is Status.SUCCEEDED

    assert [path for path, _ in requests] == ["/v1/chat/completions"] * 2
    initial, replay = (payload["messages"] for _, payload in requests)
    assert len(initial) == 1
    assert replay[1:] == [{"role": "assistant", "content": "done"}, {"role": "user", "content": "follow-up"}]
    for message, expected in zip((initial[0], replay[0]), (first, second)):
        assert set(message) == {"role", "content"} and message["role"] == "user"
        before, picture, between, attachment, after = message["content"]
        assert [before, between, after] == [{"type": "text", "text": text} for text in ("before", "between", "after")]
        assert picture["type"] == "image_url"
        assert attachment["type"] == "file" and attachment["file"]["filename"] == document.name
        for url, mime, data in ((picture["image_url"]["url"], "image/png", expected[0]),
                                (attachment["file"]["file_data"], "application/pdf", expected[1])):
            prefix, encoded = url.split(",", 1)
            assert prefix == f"data:{mime};base64"
            assert b64decode(encoded, validate=True) == data


@pytest.mark.parametrize("error,expected", [
    ({"code": "unsupported_image"}, Status.UNSUPPORTED_IMAGE),
    ({"code": "unsupported_pdf"}, Status.UNSUPPORTED_PDF),
    ({"message": "The model does not support PDF inputs. The model does not support image inputs."},
     Status.UNSUPPORTED_IMAGE),
    ({"code": "invalid_request", "message": "Invalid image payload"}, Status.FAILED),
])
def test_gateway_modality_error_sets_main_terminal_status(gateway, tmp_path, error, expected):
    builder, requests, replies = gateway
    replies.append((400, {"error": error}))
    image, document = tmp_path / "image.png", tmp_path / "document.pdf"
    image.write_bytes(png(b"\x00\xff\x00"))
    document.write_bytes(pdf(b"input"))
    context = AgentContext()
    with Agent(builder) as agent:
        result = agent.arun(context, [image, document]).join()
    assert len(requests) == 1
    assert result.status is result.events[-1].status is expected
    assert result.status.base() is (Status.FAILED if expected is Status.FAILED else Status.UNSUPPORTED)
    assert context.turns == [] and result.getTurns() == []


@pytest.mark.parametrize("data", [b"\x00\xff", b"\x89PNG\r\n\x1a\n", b"%PDF-1.7\ntruncated"])
def test_invalid_attachment_fails_before_gateway_request(gateway, tmp_path, data):
    builder, requests, _ = gateway
    attachment = tmp_path / "attachment.png"
    attachment.write_bytes(data)
    context = AgentContext()
    with Agent(builder) as agent:
        result = agent.run(context, ["describe", attachment])
    assert result.status is Status.FAILED and context.turns == []
    assert requests == []
