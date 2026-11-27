"""Private OpenAI-compatible response validation."""

import json
import math


class NativeProtocolError(RuntimeError):
    """The model response is not a complete, replayable assistant turn."""


class NativeProtocol:
    """Non-streaming completion fields without a public provider protocol."""

    class ToolRequest:
        def __init__(self, id: str, name: str, arguments: str) -> None:
            self.id = id
            self.name = name
            self.arguments = arguments

    class ModelReply:
        def __init__(
            self, content: str, tool_calls: tuple["NativeProtocol.ToolRequest", ...],
            reasoning: str | None = None,
        ) -> None:
            self.content = content
            self.tool_calls = tool_calls
            self.reasoning = reasoning

    @staticmethod
    def _rejectConstant(value: str):
        raise ValueError(f"Invalid JSON constant: {value}")

    @staticmethod
    def _rejectDuplicateKeys(pairs):
        value = {}
        for key, item in pairs:
            if key in value:
                raise ValueError(f"Duplicate JSON key: {key}")
            value[key] = item
        return value

    @staticmethod
    def _finiteFloat(value: str) -> float:
        number = float(value)
        if not math.isfinite(number):
            raise ValueError("JSON numbers must be finite")
        return number

    @classmethod
    def parseStrictJson(cls, text: str):
        if not isinstance(text, str):
            raise ValueError("JSON text is required")
        return json.loads(
            text,
            parse_float=cls._finiteFloat,
            parse_constant=cls._rejectConstant,
            object_pairs_hook=cls._rejectDuplicateKeys,
        )

    @classmethod
    def parseToolArguments(cls, arguments: str) -> dict:
        try:
            value = cls.parseStrictJson(arguments)
        except (TypeError, ValueError) as error:
            raise ValueError(
                f"arguments must be a strict JSON object: {error}"
            ) from error
        if not isinstance(value, dict):
            raise ValueError("arguments must be a JSON object")
        return value

    @staticmethod
    def partialAssistantMessage(body: object) -> dict | None:
        """Extract independently valid text from a failed completion's first choice."""
        choices = body.get("choices") if isinstance(body, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else None
        message = choice.get("message") if isinstance(choice, dict) else None
        if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
            return None
        partial = {"role": "assistant"}
        reasoning = message.get("reasoning_content")
        content = message.get("content")
        if isinstance(reasoning, str):
            partial["reasoning_content"] = reasoning
        if isinstance(content, str) and content:
            partial["content"] = content
        return partial if len(partial) > 1 else None

    @classmethod
    def parseCompletion(cls, body: object) -> "NativeProtocol.ModelReply":
        if not isinstance(body, dict):
            raise NativeProtocolError("Model response is not a JSON object")
        choices = body.get("choices")
        if not isinstance(choices, list) or not choices:
            raise NativeProtocolError("Model response has no completion choice")
        choice = choices[0]
        if not isinstance(choice, dict):
            raise NativeProtocolError("Model response choice is not an object")
        finish = choice.get("finish_reason")
        if finish in ("length", "content_filter"):
            raise NativeProtocolError(
                f"Model response was incomplete: {finish}"
            )
        if finish not in ("stop", "tool_calls"):
            raise NativeProtocolError(
                "Model response had an invalid finish reason"
            )
        message = choice.get("message")
        if not isinstance(message, dict):
            raise NativeProtocolError(
                "Model response has no assistant message"
            )
        for field, value in message.items():
            if field not in {"role", "content", "reasoning_content", "tool_calls"} and value is not None:
                raise NativeProtocolError(f"Unsupported assistant field: {field}")
        role = message.get("role", "assistant")
        if role != "assistant":
            raise NativeProtocolError(
                "Model response message is not an assistant role"
            )
        content = message.get("content")
        if content is not None and not isinstance(content, str):
            raise NativeProtocolError(
                "Model response content must be text or null"
            )
        reasoning = message.get("reasoning_content")
        if reasoning is not None and not isinstance(reasoning, str):
            raise NativeProtocolError("Model reasoning_content must be text or null")
        rawCalls = message.get("tool_calls")
        calls: list[NativeProtocol.ToolRequest] = []
        if rawCalls is not None:
            if not isinstance(rawCalls, list):
                raise NativeProtocolError("Model tool calls must be an array")
            seen: set[str] = set()
            for item in rawCalls:
                if not isinstance(item, dict):
                    raise NativeProtocolError(
                        "Model tool call is not an object"
                    )
                if set(item) != {"id", "type", "function"}:
                    raise NativeProtocolError("Unsupported model tool call fields")
                identifier = item.get("id")
                if (
                    not isinstance(identifier, str) or not identifier
                    or identifier in seen
                ):
                    raise NativeProtocolError(
                        "Model tool call ids must be unique nonempty strings"
                    )
                seen.add(identifier)
                if item.get("type") != "function":
                    raise NativeProtocolError(
                        "Model tool call type must be function"
                    )
                function = item.get("function")
                if not isinstance(function, dict):
                    raise NativeProtocolError(
                        "Model tool call has no function object"
                    )
                if set(function) != {"name", "arguments"}:
                    raise NativeProtocolError("Unsupported model function fields")
                name = function.get("name")
                if not isinstance(name, str) or not name:
                    raise NativeProtocolError(
                        "Model tool call has no function name"
                    )
                arguments = function.get("arguments")
                if not isinstance(arguments, str):
                    raise NativeProtocolError(
                        "Model tool call arguments must be JSON text"
                    )
                calls.append(cls.ToolRequest(identifier, name, arguments))
        if finish == "tool_calls" and not calls:
            raise NativeProtocolError(
                "Model response finished for tool calls without requests"
            )
        if finish == "stop" and calls:
            raise NativeProtocolError(
                "Model response stopped with unresolved tool calls"
            )
        if not calls and (content is None or not content.strip()):
            raise NativeProtocolError("Model response has no final text")
        return cls.ModelReply(content or "", tuple(calls), reasoning)
