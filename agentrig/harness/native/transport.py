"""Isolated standard-library adapter for one Native HTTP request."""

from importlib import metadata
import json
import math
import sys
from urllib.error import HTTPError, URLError
from urllib.request import (
    HTTPDefaultErrorHandler,
    HTTPErrorProcessor,
    HTTPHandler,
    HTTPSHandler,
    OpenerDirector,
    ProxyHandler,
    Request,
    UnknownHandler,
)


if __name__ == "__main__":
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError
        url = payload["url"]
        model = payload["model"]
        messages = payload["messages"]
        tools = payload.get("tools", [])
        apiKey = payload.get("apiKey")
        requestTimeout = payload["requestTimeout"]
        reasoningEffort = payload.get("reasoning_effort")
        extraHeaders = payload.get("headers", {})
        if (not isinstance(url, str) or not url or not isinstance(model, str) or not model
                or not isinstance(messages, list) or not isinstance(tools, list)
                or apiKey is not None and (not isinstance(apiKey, str) or not apiKey)
                or reasoningEffort is not None and (not isinstance(reasoningEffort, str) or not reasoningEffort.strip())
                or not isinstance(extraHeaders, dict)
                or isinstance(requestTimeout, bool) or not isinstance(requestTimeout, (int, float))
                or not math.isfinite(requestTimeout) or requestTimeout <= 0):
            raise ValueError
        reserved = {"authorization", "content-type", "host", "content-length"}
        seenHeaders = set()
        for key, value in extraHeaders.items():
            if (not isinstance(key, str) or not key
                    or any(ord(char) <= 32 or ord(char) >= 127 or char in '():<>@,;:\\"/[]?={}' for char in key)
                    or key.lower() in reserved or key.lower() in seenHeaders
                    or not isinstance(value, str)
                    or any((ord(char) < 32 and char != "\t") or ord(char) == 127 for char in value)):
                raise ValueError
            seenHeaders.add(key.lower())
        body = {"model": model, "messages": messages, "stream": False}
        if tools:
            body.update({"tools": tools, "tool_choice": "auto"})
        if reasoningEffort is not None:
            body["reasoning_effort"] = reasoningEffort
        try:
            package_version = metadata.distribution("agentrig").metadata.get("Version") or "dev"
        except metadata.PackageNotFoundError:
            package_version = "dev"
        headers = {
            "Accept": "application/json",
            "User-Agent": f"agentrig/{package_version}",
            **extraHeaders,
            "Content-Type": "application/json",
        }
        if apiKey is not None:
            headers["Authorization"] = "Bearer " + apiKey
        request = Request(
            url,
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        opener = OpenerDirector()
        for handler in (
            ProxyHandler({}), UnknownHandler(), HTTPHandler(), HTTPSHandler(),
            HTTPDefaultErrorHandler(), HTTPErrorProcessor(),
        ):
            opener.add_handler(handler)
        with opener.open(request, timeout=requestTimeout) as response:
            content = response.read().decode("utf-8")
        result = {"ok": True, "body": content}
    except HTTPError as error:
        body = None
        with error:
            if error.code in (400, 413, 415, 422):
                try:
                    content = error.read(65537)
                    if len(content) <= 65536:
                        body = content.decode("utf-8")
                except (OSError, UnicodeError):
                    pass
        result = {"ok": False, "error": f"HTTP request failed with status {error.code}",
                  "http_status": error.code, "body": body}
    except (URLError, OSError) as error:
        reason = error.reason if isinstance(error, URLError) else error
        message = "HTTP request timed out" if isinstance(reason, TimeoutError) or "timed out" in str(reason).lower() else f"Network request failed: {type(reason).__name__}"
        result = {"ok": False, "error": message}
    except (KeyError, TypeError, ValueError, UnicodeError, json.JSONDecodeError):
        result = {"ok": False, "error": "Invalid transport request"}
    except Exception:
        result = {"ok": False, "error": "Transport worker failed"}
    sys.stdout.buffer.write(
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    )
    sys.stdout.buffer.flush()
