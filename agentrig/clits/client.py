"""Isolated standard-library client for one round-scoped CLI tool request."""

import json
import math
import os
import re
import socket
import sys
from pathlib import Path


if __name__ == "__main__":
    payload_limit = 1024 * 1024
    frame_limit = 8 * payload_limit
    args = sys.argv[1:]
    directory = os.environ.get("AGENTRIG_TOOL_SOCKET_DIR")
    if not directory:
        sys.exit("AGENTRIG_TOOL_SOCKET_DIR is not configured")
    socket_dir = Path(directory)
    name = args[0] if args else ""
    try:
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name):
            raise ValueError("Provide a valid CLI tool name")
        socket_path = socket_dir / f"{name}.sock"
        if not socket_path.is_socket():
            raise ValueError(f"No registered CLI tool named {name!r}")
    except (OSError, ValueError) as exc:
        tools = sorted(path.stem for path in socket_dir.glob("*.sock") if path.is_socket())
        sys.exit(f"{exc}. Available tools: {', '.join(tools) or '(none)'}")

    try:
        if args[1:2] == ["--file"]:
            if len(args) != 3:
                raise ValueError("--file requires one path")
            with Path(args[2]).open("rb") as source:
                raw = source.read(payload_limit + 1)
        elif len(args) == 2:
            raw = args[1].encode("utf-8")
        elif len(args) == 1:
            raw = None if sys.stdin.isatty() else sys.stdin.buffer.read(payload_limit + 1) or None
        else:
            raise ValueError("Use one JSON argument, --file PATH, or JSON on stdin")

        invalid_json = None
        if raw is None:
            request = {"op": "query"}
        else:
            if len(raw) > payload_limit:
                raise ValueError("JSON submission exceeds 1 MiB")
            text = raw.decode("utf-8")
            # Tuples preserve JSON object pairs, including duplicate keys;
            # arrays remain lists. The server independently validates the text.
            try:
                pending = [json.loads(text, object_pairs_hook=tuple, parse_constant=float)]
                while pending:
                    value = pending.pop()
                    if isinstance(value, tuple):
                        if len({key for key, _ in value}) != len(value):
                            raise ValueError("Duplicate JSON key")
                        pending.extend(item for _, item in value)
                    elif isinstance(value, list):
                        pending.extend(value)
                    elif isinstance(value, float) and not math.isfinite(value):
                        raise ValueError("Non-finite JSON number")
            except (ValueError, RecursionError) as exc:
                invalid_json = str(exc)
            request = {"op": "reply", "json": text}

        frame = (json.dumps(request, separators=(",", ":")) + "\n").encode("ascii")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(5)
            connection.connect(str(socket_path))
            connection.sendall(frame)
            # A local callback may legitimately need more time than socket I/O.
            connection.settimeout(None)
            with connection.makefile("rb") as source:
                response = source.readline(frame_limit + 1)
        if len(response) > frame_limit or not response.endswith(b"\n"):
            raise ValueError("Missing or invalid CLI tool response frame")
        result = json.loads(response.decode("utf-8"))
        if not isinstance(result, dict):
            raise ValueError("Invalid CLI tool response")
        if result.get("ok") is False and result.keys() == {"ok", "error"} and isinstance(result["error"], str):
            sys.exit(result["error"])
        if invalid_json is not None:
            sys.exit(invalid_json)
        if result.get("ok") is not True or result.keys() != {"ok", "value"}:
            raise ValueError("Invalid CLI tool response")
        output = result["value"]
        if isinstance(output, str):
            print(output)
        elif output is not None:
            print(json.dumps(output, indent=2, allow_nan=False))
    except (OSError, ValueError, RecursionError) as exc:
        sys.exit(f"CLI tool {name!r}: {exc}")
