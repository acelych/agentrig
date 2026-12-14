from contextlib import closing, nullcontext
from importlib.resources import files
import json
import os
import socket
import subprocess
import sys
from threading import Event, Thread

import pytest

from agentrig import CliTool, Json, Status


pytestmark = pytest.mark.integration


class ReportTool(CliTool):
    name = "report"
    desc = "Submit observations"

    def schema(self):
        return {
            "type": "object", "title": "Report", "description": "One report",
            "properties": {
                "items": {"type": "array", "minItems": 1, "maxItems": 2, "items": {
                    "type": "integer", "minimum": 0, "maximum": 2, "validator": self.checkItem,
                }},
                "mode": {"enum": [None, 1]},
                "flag": {"const": {"enabled": True}},
                "label": {"type": ["string", "null"], "minLength": 2, "maxLength": 4},
            },
            "required": ["items", "label"], "additionalProperties": {"type": "boolean"},
        }

    def checkItem(self, value):
        return isinstance(value, (int, float))

    def hookReply(self, data):
        label = data["label"]
        data["items"].clear()
        return {**super().hookReply(data), "label": label}


@pytest.fixture
def endpoint(tmp_path, short_socket_dir):
    resources = files("agentrig.clits")
    path = short_socket_dir / "report.sock"
    env = {**os.environ, "AGENTRIG_TOOL_PYTHON": sys.executable,
           "AGENTRIG_TOOL_CLIENT": str(resources / "client.py"),
           "AGENTRIG_TOOL_SOCKET_DIR": str(short_socket_dir)}

    def invoke(*args, stdin=""):
        return subprocess.run([str(resources / "AGENTRIG_TOOL"), *args], input=stdin,
                              text=True, capture_output=True, cwd=tmp_path, env=env, timeout=10)

    return path, invoke


def test_command_queries_and_submits_via_argument_file_and_stdin(endpoint, cli_cfg):
    path, invoke = endpoint
    tool = ReportTool(cli_cfg)
    first = {"items": [1.0], "label": "AB", "mode": 1.0, "flag": {"enabled": True}}
    second = {"items": [1, 2], "label": None, "extra": False}
    third = {"items": [0], "label": "last"}
    running = tool.start(path)
    assert running.status is Status.RUNNING
    try:
        duplicate = path.with_name("duplicate.sock")
        with pytest.raises(RuntimeError):
            tool.start(duplicate)
        assert not duplicate.exists()
        for name in ((), ("unregistered",), ("../report",)):
            failure = invoke(*name)
            assert failure.returncode != 0
        query = invoke("report")
        assert query.returncode == 0
        projected = Json.loads(query.stdout)
        assert projected["schema"]["properties"]["items"]["items"] == {
            "type": "integer", "minimum": 0, "maximum": 2,
        }

        report_file = cli_cfg.env.workspace / "input report.json"
        report_file.write_text(json.dumps(second), encoding="utf-8")
        for expected, completed in (
            (first, invoke("report", json.dumps(first))),
            (second, invoke("report", "--file", str(report_file))),
            (third, invoke("report", stdin=json.dumps(third, indent=2))),
        ):
            assert completed.returncode == 0
            assert Json.loads(completed.stdout) == {"accepted": True, "label": expected["label"]}
    finally:
        initial = tool.stop()

    assert not path.exists()
    assert initial is running
    assert initial.status is Status.SUCCEEDED
    assert (initial.calls, initial.answers, initial.errors) == (3, [first, second, third], [])


def test_rejections_do_not_stop_server_or_record_discarded_answers(endpoint, cli_cfg):
    class Rejecting(ReportTool):
        def hookQuery(self):
            raise RuntimeError("query implementation failed")

        def checkItem(self, value):
            if value == 0:
                raise ValueError("business validation failed")
            if value == 1:
                return False
            if value == 2:
                return 1
            raise RuntimeError("validator implementation failed")

        def schema(self):
            schema = super().schema()
            schema["properties"]["items"]["items"]["maximum"] = 4
            schema["properties"]["items"]["items"]["validator"] = (
                lambda value: True if value == 4 else self.checkItem(value)
            )
            return schema

        def hookReply(self, data):
            if data["label"] == "deny":
                raise ValueError("business reply refused")
            if data["label"] == "oops":
                raise RuntimeError("reply implementation failed")
            if data["label"] == "bad":
                return {"number": float("nan")}
            return super().hookReply(data)

    path, invoke = endpoint
    tool = Rejecting(cli_cfg)
    invalid = [
        '{"items":[4],"label":"ok","extra":{"x":1,"x":2}}', "NaN", "Infinity", "1e999", "{",
        *[json.dumps({"items": items, "label": "ok"}) for items in (
            [True], [1.5], [-1], [5], [], [4, 4, 4], [0], [1], [2], [3],
        )],
        *[json.dumps({"items": [4], "label": label}) for label in ("x", "longer", "deny", "oops", "bad")],
        '{"items":[4]}', '{"items":[4],"label":"ok","extra":1}',
        '{"items":[4],"label":"ok","mode":true}',
        '{"items":[4],"label":"ok","flag":{"enabled":1}}',
    ]
    record = tool.start(path)
    try:
        assert invoke("report").returncode != 0
        for payload in invalid:
            completed = invoke("report", payload)
            assert completed.returncode != 0
        oversized = invoke("report", stdin=" " * (1024 * 1024 + 1))
        assert oversized.returncode != 0
        completed = invoke("report", '{"items":[4],"label":"ok"}')
        assert completed.returncode == 0
        assert Json.loads(completed.stdout) == {"accepted": True, "label": "ok"}
    finally:
        result = tool.stop()
    assert result is record
    assert result.calls == len(invalid) + 1
    assert result.status is Status.SUCCEEDED
    assert result.answers == [{"items": [4], "label": "bad"}, {"items": [4], "label": "ok"}]
    assert len(result.errors) == len(invalid) + 1
    assert all(result.errors)


@pytest.mark.parametrize("cancel", [False, True])
def test_stop_drains_or_interrupts_a_partially_read_request(endpoint, cli_cfg, monkeypatch, cancel):
    path, _ = endpoint
    tool = ReportTool(cli_cfg)
    receiving, listener_stopped = Event(), Event()
    recv, shutdown = socket.socket.recv, socket.socket.shutdown

    def observed_recv(connection, *args):
        chunk = recv(connection, *args)
        if chunk:
            receiving.set()
        return chunk

    def observed_shutdown(listener, how):
        shutdown(listener, how)
        listener_stopped.set()

    monkeypatch.setattr(socket.socket, "recv", observed_recv)
    monkeypatch.setattr(socket.socket, "shutdown", observed_shutdown)
    tool.start(path)
    result = []
    with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as partial:
        partial.settimeout(2)
        partial.connect(str(path))
        partial.sendall(b'{"op":"reply",')
        assert receiving.wait(2)
        stopper = Thread(target=lambda: result.append(tool.stop(cancel=cancel)), daemon=True)
        stopper.start()
        if cancel:
            assert partial.recv(1) == b""
        else:
            assert listener_stopped.wait(2)
            assert stopper.is_alive()
            partial.sendall(b'"json":"{\\"items\\":[1],\\"label\\":\\"ok\\"}"}\n')
            with partial.makefile("rb") as source:
                assert Json.loads(source.readline().decode("utf-8")) == {"ok": True, "value": {"accepted": True, "label": "ok"}}
        stopper.join(2)
        assert not stopper.is_alive()
    [record] = result
    assert tool.stop() is record
    assert record.status is (Status.CANCELLED if cancel else Status.SUCCEEDED)
    assert record.calls == (0 if cancel else 1)
    assert record.answers == ([] if cancel else [{"items": [1], "label": "ok"}])
    assert not path.exists()


@pytest.mark.parametrize("cancel", [False, True], ids=["normal-stop", "cancelled"])
def test_cleanup_only_failure_preserves_record_and_socket_for_retry(endpoint, cli_cfg, block_socket_unlink, cancel):
    path, invoke = endpoint
    tool = ReportTool(cli_cfg)
    record = tool.start(path)
    accepted = {"items": [1], "label": "ok"}
    try:
        assert invoke("report", json.dumps(accepted)).returncode == 0
        assert invoke("report", '{"items":[1],"label":"x"}').returncode != 0
        business_errors = record.errors.copy()
        assert len(business_errors) == 1
        with block_socket_unlink(path):
            if cancel:
                assert tool.stop(cancel=True) is record
            for _ in range(2):
                assert tool.stop() is record
                assert record.status is Status.FAILED_CLEANUP
                assert record.status.value == 101 and record.status.base() is Status.FAILED
                assert any("test-unlink-fault" in error for error in record.errors)
                assert path.is_socket()
            with pytest.raises(RuntimeError):
                tool.start(path.with_name("other.sock"))
    finally:
        assert tool.stop() is record
    assert record.status is (Status.CANCELLED if cancel else Status.SUCCEEDED)
    assert record.errors == business_errors
    assert record.answers == [accepted]
    assert not path.exists()


@pytest.mark.parametrize("cleanup_fails", [False, True], ids=["service-only", "service-and-cleanup"])
def test_service_failure_survives_repeated_stop_and_cleanup_retry(
    endpoint, cli_cfg, block_socket_unlink, fail_service_accept, cleanup_fails,
):
    path, invoke = endpoint
    tool = ReportTool(cli_cfg)
    record = tool.start(path)
    try:
        assert invoke("report", '{"items":[1],"label":"x"}').returncode != 0
        [rejection] = record.errors
        with block_socket_unlink(path) if cleanup_fails else nullcontext():
            fail_service_accept(path, record)
            for _ in range(2):
                assert tool.stop() is record
                assert record.status is Status.FAILED
                assert rejection in record.errors
                assert any("test-accept-fault" in error for error in record.errors)
                assert path.is_socket() is cleanup_fails
            service_errors = [error for error in record.errors if "test-accept-fault" in error]
            if cleanup_fails:
                assert any("test-unlink-fault" in error for error in record.errors)
                with pytest.raises(RuntimeError):
                    tool.start(path.with_name("other.sock"))
    finally:
        assert tool.stop() is record

    for cancel in (False, True):
        stopped = tool.stop(cancel=cancel)
        assert stopped is record and stopped.status is Status.FAILED
        assert stopped.errors == [rejection, *service_errors]
    assert not path.exists()
    next_record = tool.start(path)
    try:
        assert invoke("report").returncode == 0
    finally:
        assert tool.stop() is next_record
    assert next_record is not record and next_record.status is Status.SUCCEEDED
    assert record.status is Status.FAILED and record.errors == [rejection, *service_errors]


@pytest.mark.parametrize("during_validator", [False, True])
def test_cancel_returns_while_callback_is_running(endpoint, cli_cfg, monkeypatch, during_validator):
    entered, release, listener_stopped = Event(), Event(), Event()
    reply_entered = Event()
    shutdown = socket.socket.shutdown

    def observed_shutdown(listener, how):
        shutdown(listener, how)
        listener_stopped.set()

    monkeypatch.setattr(socket.socket, "shutdown", observed_shutdown)

    class Blocking(ReportTool):
        def checkItem(self, value):
            if during_validator:
                entered.set()
                assert release.wait(5)
            return super().checkItem(value)

        def hookReply(self, data):
            reply_entered.set()
            if not during_validator:
                entered.set()
                assert release.wait(5)
            return super().hookReply(data)

    path, invoke = endpoint
    tool = Blocking(cli_cfg)
    running = tool.start(path)
    data = {"items": [1], "label": "ok"}
    client = Thread(target=lambda: invoke("report", json.dumps(data)), daemon=True)
    client.start()
    results, cancelled = [], []
    stopper = Thread(target=lambda: results.append(tool.stop()), daemon=True)
    canceller = Thread(target=lambda: cancelled.append(tool.stop(cancel=True)), daemon=True)
    try:
        assert entered.wait(2)
        if during_validator:
            stopper.start()
            assert listener_stopped.wait(2)
        canceller.start()
        canceller.join(2)
        assert not canceller.is_alive()
        [record] = cancelled
        assert record is running and record.status is Status.RUNNING
        assert tool.stop(cancel=True) is record
        if during_validator:
            assert stopper.is_alive()
        with pytest.raises(RuntimeError):
            tool.start(path.with_name("other.sock"))
    finally:
        release.set()
        if stopper.ident is not None:
            stopper.join(2)
        client.join(2)
        stopped = tool.stop()
    assert not stopper.is_alive() and not client.is_alive()
    assert not path.exists() and stopped is record
    if during_validator:
        assert results == [record]
    assert reply_entered.is_set() is not during_validator
    assert record.status is Status.CANCELLED
    assert record.calls == 1
    assert record.answers == ([] if during_validator else [data])


def test_dynamic_schema_is_checked_for_queries_and_submissions(endpoint, cli_cfg):
    class Dynamic(ReportTool):
        changed = False

        def schema(self):
            schema = super().schema()
            if self.changed:
                schema["properties"]["unused"] = {"pattern": "unsupported"}
            return schema

    path, invoke = endpoint
    tool = Dynamic(cli_cfg)
    tool.start(path)
    try:
        tool.changed = True
        assert invoke("report").returncode != 0
        assert invoke("report", '{"items":[1],"label":"ok"}').returncode != 0
        tool.changed = False
        assert invoke("report").returncode == 0
        assert invoke("report", '{"items":[1],"label":"ok"}').returncode == 0
    finally:
        record = tool.stop()
    assert record.status is Status.SUCCEEDED
    assert record.calls == 2
    assert len(record.answers) == 1
    assert len(record.errors) == 2


def test_error_feedback_encoding_failure_does_not_stop_service(endpoint, cli_cfg, monkeypatch):
    path, invoke = endpoint
    tool = ReportTool(cli_cfg)
    dumps = json.dumps

    def fail_error_response(value, **kwargs):
        if isinstance(value, dict) and value.get("ok") is False:
            raise ValueError
        return dumps(value, **kwargs)

    monkeypatch.setattr(json, "dumps", fail_error_response)
    tool.start(path)
    try:
        assert invoke("report", '{"items":[1],"label":"x"}').returncode != 0
        accepted = invoke("report", '{"items":[1],"label":"ok"}')
        assert accepted.returncode == 0
        assert Json.loads(accepted.stdout) == {"accepted": True, "label": "ok"}
    finally:
        record = tool.stop()
    assert record.status is Status.SUCCEEDED
    assert record.calls == 2
    assert len(record.errors) == 1
