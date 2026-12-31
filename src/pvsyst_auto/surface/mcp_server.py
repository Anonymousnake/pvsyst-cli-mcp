"""MCP SDK transport over the shared operation registry."""

import asyncio
from collections.abc import AsyncIterator
import json
import sys
from typing import BinaryIO

from mcp import stdio_server, types
from mcp.server import Server, ServerRequestContext
from mcp.shared.message import SessionMessage

from .registry import OPERATIONS, ServiceProtocol, invoke
from .schemas import InvalidObject, decode_object


SERVER_INSTRUCTIONS = (
    "Start with pv_inspect. With no files, use action=checklist. "
    "For a known family and purpose, pv_plan_design with action=checklist also accepts partial evidence. "
    "Check missing_inputs, holds and conflicts for the requested use. "
    "Never invent inputs, citations, permissions or IDs. "
    "Read available blocks and bind supported claims first. "
    "Ask the simulator in their language, in one grouped message, for all remaining evidence and corrections. "
    "Treat verbal estimates as exploratory only. Require signed, issued authority for formal claims. "
    "Reinspect after changes. For design, revision or comparison, preview first, obtain explicit confirmation "
    "of the exact plan_sha256 and budget, then call pv_execute. "
    "Never bypass preflight or use pv_run as a shortcut."
)


def list_tools() -> types.ListToolsResult:
    return types.ListToolsResult(tools=[
        types.Tool(name=operation.name, description=operation.description,
                   input_schema=operation.request.model_json_schema())
        for operation in OPERATIONS
    ])


def create_server(service: ServiceProtocol) -> Server:
    listing = list_tools()

    async def on_list_tools(context: ServerRequestContext, params: types.PaginatedRequestParams | None):
        return listing

    async def on_call_tool(context: ServerRequestContext, params: types.CallToolRequestParams):
        payload = await asyncio.to_thread(invoke, service, params.name, params.arguments or {})
        text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return types.CallToolResult(
            content=[types.TextContent(text=text)], structured_content=payload,
            is_error=payload["status"] in ("invalid", "error"),
        )

    return Server("pvsyst", instructions=SERVER_INSTRUCTIONS,
                  on_list_tools=on_list_tools, on_call_tool=on_call_tool)


async def _request_lines(stream: BinaryIO, ready: asyncio.Future) -> AsyncIterator[str]:
    while raw := await asyncio.to_thread(stream.readline):
        try:
            line = raw.decode("utf-8")
            decode_object(line)
        except InvalidObject as error:
            identity = error.request_id
            reason = types.ErrorData(code=types.INVALID_REQUEST, message=str(error))
        except (ValueError, RecursionError):
            identity = None
            reason = types.ErrorData(code=types.PARSE_ERROR, message="Invalid UTF-8 JSON request")
        else:
            yield line
            continue
        writer = await ready
        reply = types.JSONRPCError(jsonrpc="2.0", id=identity, error=reason)
        await writer.send(SessionMessage(reply))


async def serve_stdio(service: ServiceProtocol) -> None:
    server = create_server(service)
    ready = asyncio.get_running_loop().create_future()
    async with stdio_server(stdin=_request_lines(sys.stdin.buffer, ready)) as (reader, writer):
        ready.set_result(writer)
        await server.run(reader, writer, server.create_initialization_options())
