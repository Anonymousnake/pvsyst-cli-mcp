"""In-memory JSON-RPC seam for MCP requests; no SDK, sockets or server process."""

from __future__ import annotations

from collections.abc import Callable
import json


def compact_json(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


class McpError(Exception):
    def __init__(self, code: int, message: str) -> None:
        self.code = code
        super().__init__(message)


class McpHarness:
    """Exchange detached JSON objects, validating the envelope separately from tool errors."""

    def __init__(self, exchange: Callable[[dict], dict]) -> None:
        self.exchange = exchange
        self.next_id = 1

    def request(self, method: str, params: dict | None = None) -> dict:
        identity = self.next_id
        self.next_id += 1
        request = {"jsonrpc": "2.0", "id": identity, "method": method}
        if params is not None:
            request["params"] = params
        reply = self.exchange(json.loads(compact_json(request)))
        response = json.loads(compact_json(reply))
        if not isinstance(response, dict) or response.get("jsonrpc") != "2.0":
            raise ValueError("Invalid JSON-RPC envelope")
        if type(response.get("id")) is not int or response["id"] != identity:
            raise ValueError("Mismatched response ID")
        if ("error" in response) == ("result" in response):
            raise ValueError("Expected exactly one of result or error")
        if "error" in response:
            error = response["error"]
            if not isinstance(error, dict) or type(error.get("code")) is not int:
                raise ValueError("Invalid JSON-RPC error code")
            if not isinstance(error.get("message"), str):
                raise ValueError("Invalid JSON-RPC error message")
            raise McpError(error["code"], error["message"])
        if not isinstance(response["result"], dict):
            raise ValueError("Expected an MCP result object")
        return response["result"]
