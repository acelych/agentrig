from contextlib import closing
from importlib.resources import files
import json
import os
from pathlib import Path
from queue import Queue
import shutil
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Event, Thread

import pytest

from agentrig import AgentResult, CliTool, Json
from agentrig.utils.misc import Status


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
def endpoint(tmp_path):
    resources = files("agentrig.clits")
    with TemporaryDirectory(prefix="arig-test-", dir="/tmp") as directory:
        path = Path(directory) / "report.sock"
        env = {**os.environ, "AGENTRIG_TOOL_PYTHON": sys.executable,
               "AGENTRIG_TOOL_CLIENT": str(resources / "client.py"),
               "AGENTRIG_TOOL_SOCKET_DIR": directory}

        def invoke(*args, stdin="", prefix=()):
            return subprocess.run([*prefix, str(resources / "AGENTRIG_TOOL"), *args], input=stdin,
                                  text=True, capture_output=True, cwd=tmp_path, env=env, timeout=10)

        yield path, invoke


def test_command_queries_and_submits_in_three_ways_with_round_isolation(endpoint, cli_cfg):
    class CountingReport(ReportTool):
        def hookInit(self, *, category):
            self.category = category
            self.submissions = 0

        def hookQuery(self):
            return {**super().hookQuery(), "category": self.category, "submissions": self.submissions}

        def hookReply(self, data):
            self.submissions += 1
            return super().hookReply(data)

    path, invoke = endpoint
    tool = CountingReport(cli_cfg, category="observations")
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
        assert projected["category"] == "observations"
        assert projected["submissions"] == 0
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
    assert tool.stop() is tool.stop(cancel=True) is initial
    assert initial.status is Status.SUCCEEDED
    next_running = tool.start(path)
    try:
        query = invoke("report")
        assert query.returncode == 0
        assert Json.loads(query.stdout)["submissions"] == 3
    finally:
        next_round = tool.stop()
    assert next_round is next_running and next_round is not initial
    assert next_round.status is Status.SUCCEEDED
    assert (next_round.calls, next_round.answers, next_round.errors) == (0, [], [])
    assert (initial.status, initial.calls, initial.answers, initial.errors) == (
        Status.SUCCEEDED, 3, [first, second, third], [],
    )


@pytest.mark.parametrize("terminal", [Status.SUCCEEDED, Status.CANCELLED, Status.FAILED])
def test_cli_answer_reader_wakes_on_acceptance_and_service_exit(endpoint, cli_cfg, monkeypatch, terminal):
    class Nullable(ReportTool):
        def schema(self):
            return {"type": "null"}

        def hookReply(self, data):
            return None

    path, invoke = endpoint
    tool = Nullable(cli_cfg)
    record = tool.start(path)
    result = AgentResult()
    result._clits_names = {tool.name}
    with result._condition:
        result.clits[tool.name] = record
        result._condition.notify_all()

    waits, observed = Queue(), Queue()
    wait = record._condition.wait

    def observed_wait(timeout=None):
        waits.put(None)
        return wait(timeout)

    def read_answers():
        for answer in result.getClitsIter(tool.name):
            observed.put(answer)

    monkeypatch.setattr(record._condition, "wait", observed_wait)
    reader = Thread(target=read_answers, daemon=True)
    reader.start()
    try:
        waits.get(timeout=2)
        assert invoke("report", "null").returncode == 0
        assert observed.get(timeout=2) is None
        waits.get(timeout=2)
        assert record.status is Status.RUNNING
        with monkeypatch.context() as patch:
            if terminal is Status.FAILED:
                def fail_unlink(*args, **kwargs):
                    raise PermissionError

                patch.setattr(Path, "unlink", fail_unlink)
            if terminal is Status.CANCELLED:
                assert tool.stop(cancel=True) is record
            assert tool.stop() is record
            assert record.status is terminal
            reader.join(2)
            assert not reader.is_alive()
            assert Nullable.fetch(result) is record
            assert list(result.getClitsIter(tool.name)) == [None]
    finally:
        tool.stop()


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


@pytest.mark.parametrize(("cancel", "clear_errors"), [(False, False), (True, False), (False, True)])
def test_cleanup_failure_preserves_the_record_and_socket_for_retry(endpoint, cli_cfg, monkeypatch, cancel, clear_errors):
    path, invoke = endpoint
    tool = ReportTool(cli_cfg)
    running = tool.start(path)
    assert invoke("report", '{"items":[1],"label":"ok"}').returncode == 0
    assert invoke("report", '{"items":[1],"label":"x"}').returncode != 0
    business_errors = running.errors.copy()
    assert len(business_errors) == 1

    def fail_unlink(resource, *args, **kwargs):
        assert resource == path
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", fail_unlink)
        if cancel:
            tool.stop(cancel=True)
        failed = tool.stop()
        assert failed is running
        assert failed.status is Status.FAILED
        assert failed.answers == [{"items": [1], "label": "ok"}]
        assert len(failed.errors) == 2
        assert path.exists()
        with pytest.raises(RuntimeError):
            tool.start(path.with_name("other.sock"))
    if clear_errors:
        failed.errors.clear()
    assert tool.stop() is failed
    assert failed.status is (Status.CANCELLED if cancel else Status.SUCCEEDED)
    assert failed.errors == ([] if clear_errors else business_errors)
    assert failed.answers == [{"items": [1], "label": "ok"}]
    assert not path.exists()
    tool.start(path)
    assert tool.stop().status is Status.SUCCEEDED


def test_first_stop_reports_an_exited_service_failure_then_next_stop_confirms_release(endpoint, cli_cfg, monkeypatch):
    path, invoke = endpoint
    tool = ReportTool(cli_cfg)
    running = tool.start(path)
    service = tool._thread
    assert invoke("report", '{"items":[1],"label":"x"}').returncode != 0
    business_errors = running.errors.copy()

    def fail_accept(listener):
        raise OSError

    with monkeypatch.context() as patch:
        patch.setattr(socket.socket, "accept", fail_accept)
        with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as connection:
            connection.connect(str(path))
        service.join(2)
        assert not service.is_alive()

    assert not path.exists()
    assert tool.stop(cancel=True).status is Status.FAILED
    failed = tool.stop()
    assert failed.status is Status.FAILED
    assert len(failed.errors) == len(business_errors) + 1
    assert tool.stop() is failed
    assert failed.status is Status.SUCCEEDED
    assert failed.errors[:-1] == business_errors
    assert tool.stop(cancel=True) is failed
    assert failed.status is Status.SUCCEEDED

    tool.start(path)
    record = tool.stop()
    assert record is not failed
    assert record.status is Status.SUCCEEDED
    assert record.errors == []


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
    service = tool._thread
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
        service.join(2)
        client.join(2)
    assert not stopper.is_alive() and not client.is_alive() and not service.is_alive()
    assert not path.exists()
    assert record is tool.stop()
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


def test_command_and_skill_are_accessible_from_bwrap(endpoint, cli_cfg):
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        pytest.skip("bwrap unavailable")
    path, invoke = endpoint
    directory = str(path.parent)
    sandbox = (bwrap, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--ro-bind", "/", "/",
               "--bind", directory, directory, "--")
    probe = subprocess.run([*sandbox, "/bin/true"], capture_output=True, timeout=5)
    if probe.returncode:
        pytest.skip("bwrap namespaces unavailable")
    tool = ReportTool(cli_cfg)
    tool.start(path)
    try:
        query = invoke("report", prefix=sandbox)
        assert query.returncode == 0
        assert Json.loads(query.stdout)["name"] == "report"
        reply = invoke("report", '{"items":[1],"label":"box"}', prefix=sandbox)
        assert reply.returncode == 0
        assert Json.loads(reply.stdout)["label"] == "box"
        skill = files("agentrig.clits") / "agentrig-cli-tools" / "SKILL.md"
        assert subprocess.run([*sandbox, "/bin/sh", "-c", 'test -r "$1"', "sh", str(skill)],
                              timeout=5).returncode == 0
    finally:
        result = tool.stop()
    assert result.answers == [{"items": [1], "label": "box"}]
