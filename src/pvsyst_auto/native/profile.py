"""Centralized PVsyst release profile registry, workspace matching, and bitmask constants."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from types import MappingProxyType


@dataclass(frozen=True)
class PVsystProfile:
    """Release-scoped PVsyst workspace, CLI, version tag, and flag constants."""

    family: str
    verified: bool
    workspace_basename: str
    data_ro_pattern: str
    cli_version_pattern: str
    native_text: tuple[str, ...]
    native_text_or_seed: tuple[str, ...]
    headless_record_version: str
    synth_version: str
    sfi_version: str
    pv_table_sources: frozenset[tuple[str, str]]
    cli_tracking_builds: tuple[str, ...]
    shading_flags: MappingProxyType[str, str]
    independent_mppt_bit: int = 0x400
    shading_elec_strip_mask: int = 0x00100840
    vc_root_shading_elec_mask: int = 0x00000C40
    grid_limit_enabled_bit: int = 0x01000000


PROFILES: MappingProxyType[str, PVsystProfile] = MappingProxyType(
    {
        "8.0": PVsystProfile(
            family="8.0",
            verified=False,
            workspace_basename="PVsyst8.0_Data",
            data_ro_pattern=r"PVsyst8\.0(?:\.\d+)?_Data",
            cli_version_pattern=r"\b8\.0(?:\.\d+)?\b",
            native_text=("8.0.0", "8.0.6", "8.0.7"),
            native_text_or_seed=("8.0.0", "8.0.6", "8.0.7"),
            headless_record_version="8.0.0",
            synth_version="8.0.0",
            sfi_version="8.0.0",
            pv_table_sources=frozenset({("osPVCollada", "8.0.0")}),
            cli_tracking_builds=(),
            shading_flags=MappingProxyType({"linear": "$20000100", "module_layout": "$20100900"}),
        ),
        "8.1": PVsystProfile(
            family="8.1",
            verified=True,
            workspace_basename="PVsyst8.1_Data",
            data_ro_pattern=r"PVsyst8\.1(?:\.\d+)?_Data",
            cli_version_pattern=r"\b8\.1(?:\.\d+)?\b",
            native_text=("8.1.6", "8.1.7"),
            native_text_or_seed=("8.1.0", "8.1.6", "8.1.7"),
            headless_record_version="8.1.6",
            synth_version="8.1.7",
            sfi_version="8.0.0",
            pv_table_sources=frozenset({("osPVCollada", "8.1.6"), ("osPVCollada", "8.1.7")}),
            cli_tracking_builds=(
                "PVsystCLI 8.1.6 (rev. 49278)",
                "PVsystCLI 8.1.7 (rev. 49382)",
            ),
            shading_flags=MappingProxyType({"linear": "$20000100", "module_layout": "$20100900"}),
        ),
    }
)

DEFAULT_PROFILE: PVsystProfile = PROFILES["8.1"]
EXPECTED_WORKSPACE_BASENAME: str = DEFAULT_PROFILE.workspace_basename
WORKSPACE_DIR_PATTERN = re.compile(r"^PVsyst(\d+)\.(\d+)(?:\.\d+)?_Data$", re.I)
SUPPORTED_WORKSPACE_MAJOR = 8
VERSION_PATTERN = re.compile(r"(?<![A-Za-z0-9.])v?(\d+)\.(\d+)(?:\.\d+)?\b", re.I)

SHADING_FLAGS: dict[str, str] = dict(DEFAULT_PROFILE.shading_flags)
INDEPENDENT_MPPT_BIT: int = DEFAULT_PROFILE.independent_mppt_bit
SHADING_ELEC_STRIP_MASK: int = DEFAULT_PROFILE.shading_elec_strip_mask
VC_ROOT_SHADING_ELEC_MASK: int = DEFAULT_PROFILE.vc_root_shading_elec_mask
GRID_LIMIT_ENABLED_BIT: int = DEFAULT_PROFILE.grid_limit_enabled_bit


def is_standard_workspace_basename(name_or_path: str | Path) -> bool:
    """Return True only when the basename matches PVsyst8.x_Data naming."""
    text = name_or_path.name if isinstance(name_or_path, Path) else Path(str(name_or_path)).name
    match = WORKSPACE_DIR_PATTERN.fullmatch(text.strip())
    return bool(match and int(match.group(1)) == SUPPORTED_WORKSPACE_MAJOR)


def resolve_profile(version_or_workspace: str | Path | None = None) -> tuple[PVsystProfile, str | None]:
    """Match a PVsyst release or workspace directory name to a registered profile.

    Verified releases (currently 8.1) return ``(profile, None)``. Known unverified
    releases (8.0) and unknown future/legacy releases (e.g., 8.2+) return the
    nearest compatible profile together with an explicit warning string.
    """
    if version_or_workspace is None:
        return DEFAULT_PROFILE, None
    is_path_input = isinstance(version_or_workspace, Path)
    raw = version_or_workspace.name if is_path_input else str(version_or_workspace)
    text = raw.strip()
    if not text:
        return DEFAULT_PROFILE, None
    has_path_sep = "\\" in text or "/" in text
    if has_path_sep:
        text = Path(text).name
        match = WORKSPACE_DIR_PATTERN.fullmatch(text)
    else:
        match = WORKSPACE_DIR_PATTERN.fullmatch(text) or (None if is_path_input else VERSION_PATTERN.search(text))
    if not match:
        return (
            DEFAULT_PROFILE,
            f"Workspace or version {raw!r} does not match standard PVsystX.Y_Data / X.Y format; "
            f"falling back to default verified profile {DEFAULT_PROFILE.family}.",
        )
    major, minor = int(match.group(1)), int(match.group(2))
    family = f"{major}.{minor}"
    if family in PROFILES:
        profile = PROFILES[family]
        if profile.verified:
            return profile, None
        return (
            profile,
            f"PVsyst {family} profile ({raw!r}) is not live-verified in CI; "
            "proceeding with unverified release metadata and 8.1+ syntax assumptions where needed.",
        )
    fallback = PROFILES["8.1"] if (major, minor) >= (8, 1) else (PROFILES["8.0"] if (major, minor) >= (8, 0) else DEFAULT_PROFILE)
    return (
        fallback,
        f"Unrecognized PVsyst release {family} ({raw!r}); falling back to nearest profile {fallback.family}.",
    )


def get_profile(family: str) -> tuple[PVsystProfile, str | None]:
    """Resolve an explicit release family such as '8.0' or '8.1' with fallback warning."""
    return resolve_profile(family)
