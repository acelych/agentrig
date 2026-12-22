"""Schema-checked CLI callbacks and their round-scoped Unix socket service."""

from __future__ import annotations

import json
import math
import re
import socket
from abc import ABC, abstractmethod
from collections.abc import Mapping
from errno import EBADF, ENOTCONN
from pathlib import Path
from select import POLLHUP, POLLIN, poll
from threading import Condition, Event, Thread, current_thread
from time import monotonic
from typing import TYPE_CHECKING

from ..utils.config import AgentConfig
from ..utils.misc import Json, JsonValue, Status

if TYPE_CHECKING:
    from ..utils.configbuilder import AgentConfigBuilder
    from ..utils.context import AgentContext
    from ..utils.result import AgentResult


class CliToolResult:
    def __init__(self, name: str) -> None:
        if not isinstance(name, str) or not name:
            raise ValueError("name must be a nonempty string")
        self.name = name
        self.status = Status.PENDING
        self.calls = 0
        self.answers: list[JsonValue] = []
        self.errors: list[str] = []
        self._condition = Condition()


class CliTool(ABC):
    name: str
    desc: str

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # ABCMeta has not yet assigned this class's __abstractmethods__.
        abstract = set().union(*(getattr(base, "__abstractmethods__", ()) for base in cls.__bases__))
        if any(
            getattr(member, "__isabstractmethod__", False) for member in vars(cls).values()
        ) or any(getattr(getattr(cls, key, None), "__isabstractmethod__", False) for key in abstract):
            return
        name, desc = getattr(cls, "name", None), getattr(cls, "desc", None)
        if not isinstance(name, str) or re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name) is None:
            raise TypeError("CliTool.name must be a valid tool identifier")
        if not isinstance(desc, str) or not desc.strip():
            raise TypeError("CliTool.desc must be a nonblank string")

    def __init__(self, cfg: AgentConfig, *args, **kwargs) -> None:
        if not isinstance(cfg, AgentConfig):
            raise TypeError("CliTool requires an AgentConfig")
        self.cfg = cfg
        self._socket: socket.socket | None = None
        self._thread: Thread | None = None
        self._result: CliToolResult | None = None
        self._cancel_requested = Event()
        self.hookInit(*args, **kwargs)
        CliTool.schema(self)

    @classmethod
    def hookConfigure(cls, builder: AgentConfigBuilder, *args, **kwargs) -> None:
        """Fill abstract harness prerequisites during CliToolConfigBuilder.add()."""
        current = builder.harness.allow_commands()
        if current is False:
            raise ValueError(f"CLI tool {cls.name!r} requires allow_commands=True, but it is explicitly False")
        if current is None:
            builder.harness.allow_commands(True)

    @classmethod
    def hookValidate(cls, builder: AgentConfigBuilder, *args, **kwargs) -> None:
        """Verify abstract harness prerequisites during CliToolConfigBuilder.validate()."""
        if builder.harness.allow_commands() is not True:
            raise ValueError(f"CLI tool {cls.name!r} requires allow_commands=True")

    def hookInit(self) -> None:
        """Initialize business state once; subclasses may declare business parameters."""

    def hookBeforeRun(self, context: AgentContext) -> None:
        """Prepare a tool's round-scoped projection before the Harness runs."""

    def hookAfterRun(self, context: AgentContext, result: AgentResult) -> None:
        """Finalize a tool's round-scoped state after all service cleanup."""

    @abstractmethod
    def schema(self) -> Mapping[str, object]:
        """Describe accepted JSON; the base implementation validates the override."""
        types = {"null", "boolean", "object", "array", "number", "integer", "string"}
        numeric_bounds = {"minimum", "maximum"}
        sizes = {"minLength", "maxLength", "minItems", "maxItems"}
        annotations = {"description", "title"}
        keywords = numeric_bounds | sizes | annotations | {
            "type", "properties", "required", "additionalProperties", "items", "enum", "const", "validator",
        }

        def check(node, path):
            if type(node) is bool:
                return
            if not isinstance(node, Mapping):
                raise ValueError(f"{path}: expected a schema object or boolean")
            for key, value in node.items():
                if key not in keywords:
                    raise ValueError(f"{path}: unsupported schema keyword {key!r}")
                if key == "properties":
                    valid = isinstance(value, Mapping) and all(isinstance(name, str) for name in value)
                    if valid:
                        for name, child in value.items():
                            check(child, f"{path}.properties[{name!r}]")
                elif key in ("items", "additionalProperties"):
                    check(value, f"{path}.{key}")
                    valid = True
                elif key == "type":
                    choices = value if isinstance(value, list) else [value]
                    valid = bool(choices) and all(isinstance(choice, str) and choice in types for choice in choices)
                    valid = valid and len(set(choices)) == len(choices)
                elif key == "required":
                    valid = isinstance(value, list) and all(isinstance(name, str) for name in value)
                    valid = valid and len(set(value)) == len(value)
                elif key == "validator":
                    valid = callable(value)
                elif key in numeric_bounds:
                    valid = type(value) is int or (type(value) is float and math.isfinite(value))
                elif key in sizes:
                    valid = type(value) is int and value >= 0
                elif key in annotations:
                    valid = isinstance(value, str)
                elif key == "enum":
                    valid = isinstance(value, list) and bool(value)
                    if valid:
                        Json.validate(value)
                else:  # const
                    Json.validate(value)
                    valid = True
                if not valid:
                    raise ValueError(f"{path}.{key}: invalid schema value")

        try:
            schema = self.schema()
            if not isinstance(schema, Mapping):
                raise ValueError("schema() must return a mapping")
            check(schema, "schema")
            return schema
        except RecursionError as exc:
            raise ValueError("schema is cyclic or too deeply nested") from exc

    def hookQuery(self) -> str | Mapping[str, JsonValue] | None:
        def project(node):
            if type(node) is bool:
                return node
            public = {}
            for key, value in node.items():
                if key == "properties":
                    public[key] = {name: project(child) for name, child in value.items()}
                elif key in ("items", "additionalProperties"):
                    public[key] = project(value)
                elif key != "validator":
                    public[key] = Json.copy(value)
            return public

        return {"name": self.name, "desc": self.desc, "schema": project(CliTool.schema(self))}

    def hookReply(self, data: JsonValue) -> str | Mapping[str, JsonValue] | None:
        return {"accepted": True}

    @classmethod
    def fetch(cls, result: AgentResult) -> CliToolResult:
        from ..utils.result import AgentResult

        if not isinstance(result, AgentResult):
            raise TypeError("result must be an AgentResult")
        with result._condition:
            return result.clits[cls.name]

    def start(self, socket_path: Path) -> CliToolResult:
        if self._socket is not None or self._thread is not None:
            raise RuntimeError("CLI tool already started")
        result = self._result = CliToolResult(self.name)
        self._cancel_requested.clear()
        payload_limit = 1024 * 1024
        frame_limit = 8 * payload_limit

        def equal(left, right):
            if type(left) is dict and isinstance(right, Mapping):
                return left.keys() == right.keys() and all(equal(value, right[key]) for key, value in left.items())
            if type(left) is list and isinstance(right, list):
                return len(left) == len(right) and all(equal(a, b) for a, b in zip(left, right))
            if type(left) in (int, float) and type(right) in (int, float):
                return left == right
            return type(left) is type(right) and left == right

        def validate(node, data, at):
            if type(node) is bool:
                if not node:
                    raise ValueError(f"{at}: value is not allowed")
                return
            options = node.get("type")
            kind = type(data)
            if options is not None:
                matches = {
                    "null": data is None, "boolean": kind is bool, "object": kind is dict,
                    "array": kind is list, "number": kind in (int, float), "string": kind is str,
                    "integer": kind is int or (kind is float and data.is_integer()),
                }
                if not any(matches[option] for option in ([options] if isinstance(options, str) else options)):
                    raise ValueError(f"{at}: expected type {options!r}")
            if "const" in node and not equal(data, node["const"]):
                raise ValueError(f"{at}: does not match const")
            if "enum" in node and not any(equal(data, item) for item in node["enum"]):
                raise ValueError(f"{at}: is not in enum")
            if kind is dict:
                for key in node.get("required", ()):
                    if key not in data:
                        raise ValueError(f"{at}: missing required property {key!r}")
                properties = node.get("properties", {})
                for key, value in data.items():
                    validate(properties.get(key, node.get("additionalProperties", True)), value, f"{at}[{key!r}]")
            elif kind is list:
                for index, value in enumerate(data):
                    validate(node.get("items", True), value, f"{at}[{index}]")

            limits = {int: ("minimum", "maximum", data), float: ("minimum", "maximum", data)}
            if kind is str:
                limits[kind] = ("minLength", "maxLength", len(data))
            elif kind is list:
                limits[kind] = ("minItems", "maxItems", len(data))
            if kind in limits:
                low, high, measured = limits[kind]
                if low in node and measured < node[low]:
                    raise ValueError(f"{at}: below {low} ({node[low]})")
                if high in node and measured > node[high]:
                    raise ValueError(f"{at}: above {high} ({node[high]})")
            if "validator" in node:
                value = Json.copy(data)
                if self._cancel_requested.is_set():
                    return
                if node["validator"](value) is not True:
                    raise ValueError(f"{at}: validator rejected the value or did not return True")

        def readFrame(connection):
            deadline = monotonic() + 5
            frame = bytearray()
            while not self._cancel_requested.is_set():
                if monotonic() >= deadline:
                    raise ValueError("Timed out waiting for a complete request")
                try:
                    chunk = connection.recv(min(65536, frame_limit + 1 - len(frame)))
                except TimeoutError:
                    continue
                if not chunk:
                    raise ValueError("Incomplete JSON request")
                frame.extend(chunk)
                if len(frame) > frame_limit:
                    raise ValueError("Request exceeds the frame size limit")
                end = frame.find(b"\n", len(frame) - len(chunk))
                if end != -1:
                    if end != len(frame) - 1:
                        raise ValueError("Expected one JSON request per connection")
                    return Json.loads(frame[:-1].decode("utf-8"))
            return None

        def encode(message):
            # Callback values have already been validated; adapt non-dict mappings for the encoder.
            frame = (json.dumps(message, allow_nan=False, separators=(",", ":"), default=dict) + "\n").encode("ascii")
            if len(frame) > frame_limit:
                raise ValueError("Response exceeds the frame size limit")
            return frame

        def serve():
            with result._condition:
                # If Thread.start() raised after launching us, startup owns rollback.
                if result.status is not Status.RUNNING:
                    return
            failed = False
            try:
                readiness = poll()
                readiness.register(listener, POLLIN)
                while not self._cancel_requested.is_set():
                    events = readiness.poll(100)
                    if not events:
                        continue
                    _, flags = events[0]
                    if flags & POLLHUP or self._cancel_requested.is_set():
                        break
                    if not flags & POLLIN:
                        raise OSError("CLI tool listener is unavailable")
                    try:
                        connection, _ = listener.accept()
                    except BlockingIOError:
                        continue
                    except OSError:
                        if any(flags & POLLHUP for _, flags in readiness.poll(0)):
                            break
                        raise
                    with connection:
                        if self._cancel_requested.is_set():
                            break
                        connection.settimeout(0.1)
                        try:
                            request = readFrame(connection)
                            if self._cancel_requested.is_set():
                                break
                            if request == {"op": "query"}:
                                reply = False
                            elif type(request) is dict and request.get("op") == "reply" and request.keys() == {"op", "json"}:
                                reply = True
                                result.calls += 1
                            else:
                                raise ValueError("Invalid CLI tool request")
                        except OSError:
                            result.errors.append("Could not receive CLI tool request")
                            continue
                        except (ValueError, RecursionError) as exc:
                            message = str(exc)
                        else:
                            try:
                                if reply:
                                    payload = request["json"]
                                    if not isinstance(payload, str) or len(payload.encode("utf-8")) > payload_limit:
                                        raise ValueError("Expected a JSON submission of at most 1 MiB")
                                    data = Json.loads(payload)
                                    validate(CliTool.schema(self), data, "$")
                                    callback_data = Json.copy(data)
                                    if self._cancel_requested.is_set():
                                        break
                                    output = self.hookReply(callback_data)
                                    with result._condition:
                                        result.answers.append(data)
                                        result._condition.notify_all()
                                else:
                                    if self._cancel_requested.is_set():
                                        break
                                    output = self.hookQuery()
                            except ValueError as exc:
                                message = str(exc) if reply else "Internal CLI tool query error"
                            except Exception:
                                message = "Internal CLI tool callback error"
                            else:
                                try:
                                    if output is not None and not isinstance(output, (str, Mapping)):
                                        raise ValueError("Expected a string, JSON object or null")
                                    Json.validate(output)
                                    response = encode({"ok": True, "value": output})
                                except Exception:
                                    message = "Invalid CLI tool callback response"
                                else:
                                    message = None
                        if message is not None:
                            result.errors.append(message)
                            try:
                                # ASCII JSON can use 12 bytes for one input character.
                                response = encode({"ok": False, "error": message[:(frame_limit - 64) // 12]})
                            except Exception:
                                response = b'{"ok":false,"error":"Invalid CLI tool error response"}\n'
                        if self._cancel_requested.is_set():
                            break
                        try:
                            connection.sendall(response)
                        except OSError:
                            result.errors.append("Could not send CLI tool response")
            except BaseException as exc:
                failed = True
                result.errors.append(f"CLI tool service failed: {exc}")
            finally:
                try:
                    listener.shutdown(socket.SHUT_RDWR)
                    Path(listener.getsockname()).unlink(missing_ok=True)
                    listener.close()
                except BaseException as exc:
                    result.errors.append(f"CLI tool cleanup failed: {exc}")
                else:
                    self._socket = None
                finally:
                    with result._condition:
                        if failed:
                            result.status = Status.FAILED
                        elif self._socket is not None:
                            result.status = Status.FAILED_CLEANUP
                        else:
                            result.status = Status.CANCELLED if self._cancel_requested.is_set() else Status.SUCCEEDED
                        result._condition.notify_all()

        # One UTF-8 JSON line each way. Keeping the reply payload as JSON text
        # lets the server count submissions even when their JSON cannot be parsed.
        bound = False
        try:
            path = Path(socket_path).absolute()
            listener = self._socket = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            listener.bind(str(path))
            bound = True
            listener.listen()
            listener.setblocking(False)
            thread = Thread(target=serve, daemon=True, name=f"agentrig-cli-{result.name}")
            with result._condition:
                thread.start()
                self._thread = thread
                result.status = Status.RUNNING
        except BaseException as exc:
            result.errors.append(f"CLI tool startup failed: {exc}")
            try:
                if self._socket is not None:
                    try:
                        if bound:
                            path.unlink(missing_ok=True)
                        listener.close()
                    except BaseException as cleanup_error:
                        result.errors.append(f"CLI tool cleanup failed: {cleanup_error}")
                    else:
                        self._socket = None
            finally:
                with result._condition:
                    result.status = Status.FAILED
                    result._condition.notify_all()
            raise
        return result

    def stop(self, cancel: bool = False) -> CliToolResult:
        listener, thread, result = self._socket, self._thread, self._result
        if result is None:
            raise RuntimeError("CLI tool has no round to stop")
        if cancel:
            with result._condition:
                if result.status is Status.RUNNING and thread is not None and thread.is_alive():
                    self._cancel_requested.set()
            return result

        # The first wait reports the worker's outcome. A later stop can retry cleanup.
        if thread is current_thread():
            raise RuntimeError("Cannot wait for a CLI tool from its callback")
        if thread is not None:
            if listener is not None and thread.is_alive():
                try:
                    listener.shutdown(socket.SHUT_RDWR)
                except OSError as exc:
                    if exc.errno not in (EBADF, ENOTCONN):
                        with result._condition:
                            if result.status is Status.RUNNING:
                                self._cancel_requested.set()
                        thread.join()
                        self._thread = None
                        raise
            thread.join()
            self._thread = None
            return result
        if listener is not None:
            cleanup_error = None
            try:
                if listener.fileno() != -1:
                    path = listener.getsockname()
                    if path:
                        Path(path).unlink(missing_ok=True)
                    listener.close()
            except OSError as exc:
                cleanup_error = exc
            with result._condition:
                # Only the trailing diagnostic belongs to the outstanding cleanup.
                if result.errors:
                    result.errors.pop()
                if cleanup_error is not None:
                    result.errors.append(f"CLI tool cleanup failed: {cleanup_error}")
                else:
                    self._socket = None
                    if result.status is Status.FAILED_CLEANUP:
                        result.status = Status.CANCELLED if self._cancel_requested.is_set() else Status.SUCCEEDED
                        result._condition.notify_all()
        return result
