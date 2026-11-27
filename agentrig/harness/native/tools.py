"""The native harness's explicit system tool set and argument validation."""

import json
from copy import deepcopy
from importlib.resources import files

from .model import NativeProtocol


class NativeTools:
    RUN_COMMAND = "run_command"
    KNOWN_TOOLS = (RUN_COMMAND,)
    _DEFINITIONS = {
        RUN_COMMAND: {
            "type": "function",
            "function": {
                "name": RUN_COMMAND,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "argv": {
                            "type": "array",
                            "items": {"type": "string"},
                            "minItems": 1,
                        },
                        "input": {"type": "string"},
                    },
                    "required": ["argv"],
                    "additionalProperties": False,
                },
            },
        },
    }

    @classmethod
    def definitions(cls, allowedTools: tuple[str, ...]) -> list[dict]:
        if cls.RUN_COMMAND not in allowedTools:
            return []
        description = files("agentrig").joinpath(
            "prompts", "native-run-command.md",
        ).read_text(encoding="utf-8").strip()
        definition = deepcopy(cls._DEFINITIONS[cls.RUN_COMMAND])
        definition["function"]["description"] = description
        return [definition]

    @classmethod
    def validateRunCommand(cls, arguments: str) -> dict:
        values = NativeProtocol.parseToolArguments(arguments)
        unknown = set(values) - {"argv", "input"}
        if unknown:
            raise ValueError(
                f"unknown run_command parameters: {sorted(unknown)}"
            )
        argv = values.get("argv")
        if not isinstance(argv, list) or not argv:
            raise ValueError(
                "run_command argv must be a nonempty array of strings"
            )
        if any(not isinstance(item, str) for item in argv):
            raise ValueError(
                "run_command argv must contain only strings"
            )
        if not argv[0]:
            raise ValueError(
                "run_command argv must start with a nonempty string"
            )
        if any("\x00" in item for item in argv):
            raise ValueError("run_command argv must not contain NUL")
        input = values.get("input", "")
        if not isinstance(input, str):
            raise ValueError("run_command input must be a string")
        try:
            for item in argv:
                item.encode("utf-8")
            input.encode("utf-8")
        except UnicodeEncodeError as error:
            raise ValueError(
                "run_command argv and input must be UTF-8 encodable"
            ) from error
        return {"argv": list(argv), "input": input}

    @classmethod
    def failureContent(cls, status: str, message: str) -> str:
        return json.dumps(
            {"status": status, "error": message}, ensure_ascii=False,
        )

    @classmethod
    def executionContent(
        cls, returncode: int | None, stdout: str, stderr: str,
    ) -> str:
        return json.dumps(
            {"returncode": returncode, "stdout": stdout, "stderr": stderr},
            ensure_ascii=False,
        )
