"""Composition root for the product CLI and MCP server."""

from .native.session import NativeProvider, NativeWorkspaceSession
from .service import StudyService


def build_service(provider: NativeProvider, *, extensions=()) -> StudyService:
    if extensions:
        raise ValueError("no maintenance extensions are enabled")

    def sessions(inputs, *, case_id, budget, replay):
        backend = provider.backend(inputs, case_id=case_id, budget=budget, replay=replay)
        return NativeWorkspaceSession(backend)

    return StudyService(provider, sessions)


def main() -> None:
    raise SystemExit("V2 foundation: the product CLI is not available yet.")


def mcp_main() -> None:
    raise SystemExit("V2 foundation: the MCP server is not available yet.")
