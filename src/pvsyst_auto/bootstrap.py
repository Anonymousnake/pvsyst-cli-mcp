"""Composition root for the product CLI and MCP server."""

from functools import cached_property
from hashlib import sha256
from importlib.metadata import EntryPoint, PackageNotFoundError, distribution
import os
from pathlib import Path

from .native.session import NativeProvider, NativeWorkspaceSession
from .service import StudyService


def maintenance_extension(name):
    if name == "bess":
        from .extensions import bess
        return bess
    if name == "bom":
        from .extensions import bom
        return bom
    if name == "routing":
        from .extensions import routing
        return routing
    raise ValueError("unknown maintenance extension")


def build_service(provider: NativeProvider, *, extensions=()) -> StudyService:
    enabled = {}
    for name in extensions:
        if name in enabled:
            raise ValueError("duplicate maintenance extension")
        enabled[name] = maintenance_extension(name)

    def sessions(inputs, *, case_id, budget=None, replay=False):
        backend = provider.backend(inputs, case_id=case_id, budget=budget, replay=replay)
        return NativeWorkspaceSession(backend)

    return StudyService(provider, sessions, extensions=enabled)


def _native_workspace(root: Path) -> Path:
    override = os.environ.get("PVSYST_NATIVE_WORKSPACE")
    if override:
        path = Path(override)
        if not path.is_absolute():
            raise ValueError("absolute native workspace required")
        return path
    local_app = os.environ.get("LOCALAPPDATA")
    if os.name == "nt" and local_app and Path(local_app).is_absolute():
        digest = sha256(str(root).casefold().encode("utf-8")).hexdigest()[:16]
        return Path(local_app) / "pvsyst-cli-mcp" / "native-runs" / digest
    return root / ".pvsyst" / "native"


class OfflineProvider:
    """Allow source inspection without binding another installation's native runtime."""

    runtime = None
    version = None

    @cached_property
    def files(self):
        # Use the same declared factory as the installed wheel. Source checkouts may
        # have no distribution metadata or a different wheel on sys.path.
        project = Path(__file__).resolve().parents[2] / "pyproject.toml"
        group = "pvsyst_auto.native"
        if project.is_file():
            try:
                import tomllib
            except ModuleNotFoundError:
                import tomli as tomllib
            with project.open("rb") as stream:
                target = tomllib.load(stream)["project"]["entry-points"][group]["windows"]
            factory = EntryPoint(name="windows", group=group, value=target)
        else:
            package = distribution("pvsyst-cli-mcp")
            factory, = package.entry_points.select(group=group, name="windows")
        return factory.load().files

    def convert(self, station, weather):
        raise ValueError("Install the V2 Windows wheel to prepare native inputs.")


def _provider(root):
    try:
        package = distribution("pvsyst-cli-mcp")
    except PackageNotFoundError:
        return OfflineProvider()
    if Path(package.locate_file("pvsyst_auto/bootstrap.py")).resolve() != Path(__file__).resolve():
        return OfflineProvider()
    factories = package.entry_points.select(group="pvsyst_auto.native", name="windows")
    if len(factories) != 1:
        return OfflineProvider()
    override = os.environ.get("PVSYST_CLI")
    base = Path(override if override is not None else os.environ.get("ProgramFiles", ""))
    if not base.is_absolute():
        return OfflineProvider()
    executable = base if override is not None else base / "PVsyst8.1.7" / "PVsystCLI.exe"
    factory, = factories
    return factory.load()(executable, _native_workspace(root))


def build_operations(*, root=None, provider=None):
    from .surface.operations import StudyOperations

    workspace = Path(root or os.environ.get("PVSYST_WORKSPACE", ".")).resolve(strict=True)
    service = build_service(provider if provider is not None else _provider(workspace),
                            extensions=("bess", "bom", "routing"))
    return StudyOperations(service, workspace)


def main() -> int:
    from .surface.cli import main as cli

    return cli(build_operations())


def mcp_main() -> int:
    from .surface.cli import main as cli

    return cli(build_operations(), ("mcp-serve",))
