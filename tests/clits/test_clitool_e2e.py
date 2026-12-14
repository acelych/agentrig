"""Exercise CLI submissions through Native and a loopback model server."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread

import pytest

from agentrig import (
    Agent, AgentConfigBuilder, AgentContext, Answer, ApiFormat,
    CliTool, EnvConfigBuilder, Json, ModelSpec, Prompt, ProviderSpec, Status, ToolDesc,
)


pytestmark = [pytest.mark.e2e, pytest.mark.fake_model]


class ReserveSlot(CliTool):
    name = "reserve_slot"
    desc = "Reserve a slot."

    def schema(self):
        return {"type": "integer", "enum": [1, 2]}

    def hookReply(self, data):
        if data == 1:
            raise ValueError("Slot is already reserved")
        return {"receipt": 100 + data}


class RecordBooking(CliTool):
    name = "record_booking"
    desc = "Record or confirm a booking receipt."

    def schema(self):
        return {
            "type": "object",
            "properties": {"receipt": {"type": "integer"}, "confirmed": {"type": "boolean"}},
            "required": ["receipt", "confirmed"],
            "additionalProperties": False,
        }


class BookingModel:
    @staticmethod
    def command(call_id, tool, *args):
        return {"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id,
            "type": "function",
            "function": {
                "name": "run_command",
                "arguments": json.dumps({"argv": ["AGENTRIG_TOOL", tool.name, *args]}),
            },
        }]}

    @staticmethod
    def success(output):
        assert output["returncode"] == 0, output
        return Json.loads(output["stdout"])

    def respond(self, request):
        messages = request["messages"]
        latest = messages[-1]
        feedback = {message["tool_call_id"]: Json.loads(message["content"])
                    for message in messages if message["role"] == "tool"}

        if latest["role"] == "user":
            if not feedback:
                reply = self.command("query", ReserveSlot)
                reply["tool_calls"].insert(0, {
                    "id": "direct-reserve", "type": "function",
                    "function": {"name": ReserveSlot.name, "arguments": "{}"},
                })
                return reply
            # The second run can confirm only a receipt received and recorded in the first.
            assert self.success(feedback["record"])["accepted"] is True
            receipt = self.success(feedback["retry"])["receipt"]
            return self.command("confirm", RecordBooking, json.dumps({"receipt": receipt, "confirmed": True}))

        assert latest["role"] == "tool"
        call_id = latest["tool_call_id"]
        output = feedback[call_id]
        if call_id in {"query", "attempt"}:
            schema = self.success(feedback["query"])["schema"]
            assert schema["type"] == "integer"
            first, alternative = schema["enum"]
            if call_id == "query":
                assert feedback["direct-reserve"]["status"] == "unsupported"
                return self.command("attempt", ReserveSlot, json.dumps(first))
            assert output["returncode"] != 0 and output["stderr"] and not output["stdout"], output
            return self.command("retry", ReserveSlot, json.dumps(alternative))
        if call_id == "retry":
            receipt = self.success(output)["receipt"]
            return self.command("record", RecordBooking, json.dumps({"receipt": receipt, "confirmed": False}))
        assert call_id in {"record", "confirm"}
        assert self.success(output)["accepted"] is True
        return {"role": "assistant", "content": "Done"}


@pytest.fixture
def cli_home(monkeypatch):
    with TemporaryDirectory(prefix="arig-", dir="/tmp") as directory:
        home = Path(directory)
        monkeypatch.setattr(EnvConfigBuilder, "HOME", home)
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CONTEXTS", home / "contexts")
        monkeypatch.setattr(EnvConfigBuilder, "HOME_CACHE", home / "cache")
        yield home


def test_native_cli_tools_recover_from_rejection_and_isolate_run_results(tmp_path, cli_home):
    model = BookingModel()
    model_errors = []
    requests = []
    declaration = ToolDesc(ReserveSlot.name, "native-declaration-probe-39a8")
    guidance = "native-guidance-probe-f307"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                assert self.path == "/v1/chat/completions"
                request = Json.loads(self.rfile.read(int(self.headers["Content-Length"])).decode("utf-8"))
                requests.append(request)
                message = model.respond(request)
            except Exception as error:
                model_errors.append(error)
                self.send_error(500)
                return
            body = json.dumps({"choices": [{
                "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                "message": message,
            }]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            api_format = ApiFormat.OPENAI_COMPATIBLE
            provider = ProviderSpec("local", api_format, f"http://127.0.0.1:{server.server_port}/v1", "test-key")
            builder = AgentConfigBuilder().env.workspace(tmp_path).harness.name("native")
            builder.harness.options({"allowedTools": ["run_command"], "requestTimeout": 5})
            builder.provider.providers([provider]).provider.model(ModelSpec("local", api_format, "booking-model"))
            builder.clits.add(ReserveSlot).clits.add(RecordBooking)

            context = AgentContext()
            context.persist.tools.append(declaration)
            context.persist.instructions.append(guidance)
            with Agent(builder) as agent:
                socket_dir = Path(agent.cfg.env.getEnv()["AGENTRIG_TOOL_SOCKET_DIR"])
                assert socket_dir.parent == cli_home / "cache" / "clits"
                first_prompt = Prompt("Reserve and record a booking.")
                first = agent.run(context, first_prompt)
                assert not model_errors
                assert first.status is Status.SUCCEEDED
                assert first.turns[0] is context.turns[0] is first_prompt
                assert not context.persist.skills
                assert not list(socket_dir.iterdir())
                second_prompt = Prompt("Confirm the recorded booking.")
                second = agent.arun(context, second_prompt)
                confirmations = list(second.getClitsIter(RecordBooking.name))
                turns = list(second.getTurnsIter())
                assert not model_errors
                assert second.status is Status.SUCCEEDED
                assert turns[0] is context.turns[len(first.turns)] is second_prompt
                assert isinstance(turns[-1], Answer)
                assert confirmations == [{"receipt": 102, "confirmed": True}]
                assert not context.persist.skills
                assert not list(socket_dir.iterdir())
        finally:
            server.shutdown()
            thread.join()

    assert not socket_dir.exists()
    visible = json.dumps([message["content"] for message in requests[0]["messages"]])
    assert all(marker in visible for marker in (declaration.description, guidance, ReserveSlot.desc, RecordBooking.desc))
    assert all([tool["function"]["name"] for tool in request["tools"]] == ["run_command"] for request in requests)
    reservation = ReserveSlot.fetch(first)
    assert reservation is first.clits[ReserveSlot.name]
    assert (reservation.status, reservation.calls, reservation.answers) == (Status.SUCCEEDED, 2, [2])
    assert len(reservation.errors) == 1
    assert ReserveSlot.fetch(second) is not reservation
    for record, calls, answers in (
        (RecordBooking.fetch(first), 1, [{"receipt": 102, "confirmed": False}]),
        (ReserveSlot.fetch(second), 0, []),
        (RecordBooking.fetch(second), 1, [{"receipt": 102, "confirmed": True}]),
    ):
        assert record.status is Status.SUCCEEDED
        assert (record.calls, record.answers, record.errors) == (calls, answers, [])
