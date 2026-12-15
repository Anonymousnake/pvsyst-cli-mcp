"""Bind a tool call to its owning server without changing process environment variables."""
from __future__ import annotations

from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass, field
import os
from pathlib import Path
from threading import Lock

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from pvsyst_auto.api._schema_compact import compact_tool_schema
from pvsyst_auto.native.cli import PVsystCLI, transient_retries_from_environment


@dataclass(frozen=True)
class ServerConfig:
    cli_path: str | Path | None = None
    workspace: str | Path | None = None
    builtin_components: str | Path | None = None
    queue_timeout: float = 3600
    max_transient_retries: int = 1

    @classmethod
    def from_environment(cls) -> ServerConfig:
        timeout = os.getenv("PVSYST_CLI_QUEUE_TIMEOUT")
        return cls(os.getenv("PVSYST_CLI"), os.getenv("PVSYST_WORKSPACE"),
                   os.getenv("PVSYST_BUILTIN_COMPONENTS"), float(timeout) if timeout else 3600,
                   transient_retries_from_environment())

    def __post_init__(self):
        if type(self.max_transient_retries) is not int or not 0 <= self.max_transient_retries <= 3:
            raise ValueError("max_transient_retries must be an integer in 0..3")
        for name in ("cli_path", "workspace", "builtin_components"):
            value = getattr(self, name)
            if value:
                object.__setattr__(self, name, Path(value).resolve())


@dataclass
class Runtime:
    config: ServerConfig
    _lock: Lock = field(default_factory=Lock, init=False, repr=False)
    _client: PVsystCLI | None = field(default=None, init=False, repr=False)

    def client(self) -> PVsystCLI:
        with self._lock:
            if self._client is None:
                cfg = self.config
                if not cfg.cli_path or not cfg.workspace:
                    raise ValueError("Set PVSYST_CLI and PVSYST_WORKSPACE or supply a ServerConfig")
                self._client = PVsystCLI(cfg.cli_path, cfg.workspace, queue_timeout=cfg.queue_timeout,
                                         max_transient_retries=cfg.max_transient_retries)
            return self._client


current_runtime: ContextVar[Runtime | None] = ContextVar("pvsyst_server_runtime", default=None)


class ProjectServer(MCPServer):
    """Preserve the SDK's validation schema and compact only the public listing."""
    def __init__(self, instructions: str, runtime: Runtime | None, groups: tuple[str, ...]):
        super().__init__("pvsyst-cli", instructions=instructions)
        self.runtime = runtime
        self.tool_groups = groups
        self.accepted_arguments: dict[str, frozenset[str]] = {}
        self._schema_views: dict[str, tuple[dict, dict]] = {}

    async def list_tools(self):
        tools = await super().list_tools()
        listed = []
        for tool in tools:
            previous = self._schema_views.get(tool.name)
            if previous is None or previous[0] != tool.input_schema:
                previous = (deepcopy(tool.input_schema), compact_tool_schema(tool.input_schema))
                self._schema_views[tool.name] = previous
            # Copy only after substituting the compact view. The full SDK schema can be many times larger.
            view = tool.model_copy(update={"input_schema": previous[1]})
            listed.append(view.model_copy(deep=True))
        return listed

    async def call_tool(self, name, arguments, context=None):
        if name in self.accepted_arguments and isinstance(arguments, dict):
            extra = set(arguments) - self.accepted_arguments[name]
            if extra:
                allowed = ", ".join(sorted(self.accepted_arguments[name]))
                raise ToolError(f"Unknown argument(s) for {name}: {', '.join(sorted(extra))}. Accepted arguments: {allowed}")
        token = current_runtime.set(self.runtime)
        try:
            return await super().call_tool(name, arguments, context)
        finally:
            current_runtime.reset(token)
