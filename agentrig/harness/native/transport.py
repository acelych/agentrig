"""Self-contained standard-library HTTP worker for one chat completion.

The caller starts this file with an isolated Python interpreter inside the
invocation environment. All request data arrives on stdin; stdout is exactly
one JSON result. HTTP failures intentionally omit response bodies and header
values so credentials and provider diagnostics cannot leak into Agent errors.
"""

import json
import math
import sys
from urllib.error import HTTPError, URLError
from urllib.request import (
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)


def _rejectConstant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _rejectDuplicateKeys(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"Duplicate JSON key: {key}")
        value[key] = item
    return value


def _finiteFloat(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JSON numbers must be finite")
    return number


def _strictLoads(text):
    return json.loads(
        text,
        parse_float=_finiteFloat,
        parse_constant=_rejectConstant,
        object_pairs_hook=_rejectDuplicateKeys,
    )


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _reject(message):
    return {"ok": False, "error": message}


def _request(payload):
    if not isinstance(payload, dict):
        return _reject("Invalid transport request")
    url = payload.get("url")
    model = payload.get("model")
    messages = payload.get("messages")
    tools = payload.get("tools", [])
    apiKey = payload.get("apiKey")
    requestTimeout = payload.get("requestTimeout")
    reasoningEffort = payload.get("reasoning_effort")
    if not isinstance(url, str) or not url:
        return _reject("Invalid transport URL")
    if not isinstance(model, str) or not model:
        return _reject("Invalid transport model")
    if not isinstance(messages, list) or not isinstance(tools, list):
        return _reject("Invalid transport messages or tools")
    if reasoningEffort is not None and (
        not isinstance(reasoningEffort, str) or not reasoningEffort.strip()
    ):
        return _reject("Invalid transport reasoning effort")
    if apiKey is not None and (not isinstance(apiKey, str) or not apiKey):
        return _reject("Invalid transport credential")
    if (
        isinstance(requestTimeout, bool)
        or not isinstance(requestTimeout, (int, float))
        or not requestTimeout > 0
    ):
        return _reject("Invalid transport request timeout")
    body = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if tools:
        body["tools"] = tools
        body["tool_choice"] = "auto"
    if reasoningEffort is not None:
        body["reasoning_effort"] = reasoningEffort
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "agentrig/0.1.0",
    }
    if apiKey is not None:
        headers["Authorization"] = "Bearer " + apiKey
    request = Request(
        url,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=requestTimeout) as response:
            content = response.read()
    except HTTPError as error:
        error.close()
        return _reject(f"HTTP request failed with status {error.code}")
    except URLError as error:
        reason = error.reason
        if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower():
            return _reject("HTTP request timed out")
        return _reject(f"Network request failed: {type(reason).__name__}")
    except OSError as error:
        if isinstance(error, TimeoutError) or "timed out" in str(error).lower():
            return _reject("HTTP request timed out")
        return _reject(f"Network request failed: {type(error).__name__}")
    try:
        value = _strictLoads(content.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _reject("HTTP response was not valid UTF-8 JSON")
    return {"ok": True, "body": value}


def main() -> int:
    try:
        raw = sys.stdin.buffer.read()
        payload = _strictLoads(raw.decode("utf-8"))
        result = _request(payload)
    except (UnicodeDecodeError, ValueError):
        result = _reject("Invalid transport request")
    except Exception:
        result = _reject("Transport worker failed")
    sys.stdout.buffer.write(
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    )
    sys.stdout.buffer.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
