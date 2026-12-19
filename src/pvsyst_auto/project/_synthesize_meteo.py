"""Site and weather bootstrap records and roof-plane inference for synthesized projects."""
from __future__ import annotations

import math
from pathlib import Path

from pvsyst_auto.project.paths import clear_pending_synthetic_bootstrap, safe_filename, workspace_file
from pvsyst_auto.pvobject import FIELD
from pvsyst_auto.validation import SYNTH_VERSION, clean_line_text as _clean_text, finite_number as _finite
from pvsyst_auto.weather.preparation import read_object_prefix

DEFAULT_PROJECT_SITE, DEFAULT_PROJECT_SITE_NAME, DEFAULT_PROJECT_MET = "TemplateSite.SIT", "TemplateSite", "TemplateMeteo.MET"
_NORMAL_TOL = 1e-6


def placeholder_site_block(site_name: str = DEFAULT_PROJECT_SITE,
                           site_identity: str = DEFAULT_PROJECT_SITE_NAME) -> tuple[str, list[str]]:
    """Return minimal valid pvSite body lines used only before real weather is bound."""
    safe_filename(site_name, ".SIT")
    ident = _clean_text(site_identity, "site_identity")
    return ident, [
        f"Comment={ident};;", f"Version={SYNTH_VERSION}", "Flags=$0006083F", f"NomF={site_name}",
        f"Site={ident}", "Latitude=46.2400", "Longitude=6.1100", "Altitude=425",
        "TimeZone=1.0", "HLeg=True", "UnitsDisp=kWh_m2_m", "Albedo=0.20",
    ]


def load_site_block(site_path: Path) -> tuple[str, str, list[str]]:
    """Parse a workspace .SIT file into (nom_f, site_identity, body_lines)."""
    try:
        text = site_path.read_bytes().decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"SIT file {site_path.name} must be UTF-8 text") from exc
    if "\x00" in text:
        raise ValueError(f"SIT file {site_path.name} contains NUL bytes")
    lines = [line.rstrip("\r\n") for line in text.splitlines()]
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) < 3 or lines[0].strip() != "PVObject_=pvSite" or lines[-1].strip() != "End of PVObject pvSite":
        raise ValueError(f"SIT file {site_path.name} is not a valid pvSite object")
    body = [line.strip() for line in lines[1:-1] if line.strip()]
    if any(line.startswith(("PVObject_", "End of PVObject")) for line in body):
        raise ValueError(f"SIT file {site_path.name} must contain one non-nested pvSite object")
    nom_f, site_identity, updated_body = None, None, []
    for line in body:
        if match := FIELD.fullmatch(line):
            if match[1] == "NomF":
                nom_f = match[2]
                updated_body.append(f"NomF={site_path.name}")
                continue
            if match[1] == "Site":
                site_identity = match[2]
        updated_body.append(line)
    if nom_f is None:
        updated_body.insert(0, f"NomF={site_path.name}")
    if not site_identity:
        site_identity = site_path.stem
        updated_body.insert(1, f"Site={site_identity}")
    return site_path.name, site_identity, updated_body


def _is_pvmeteo_file(met_path: Path) -> bool:
    """Check whether the first non-empty header line declares a pvMeteo object."""
    with met_path.open("rb") as stream:
        prefix = stream.read(4096)
    for index, raw_line in enumerate(prefix.split(b"\n"), start=1):
        line = raw_line.rstrip(b"\r")
        if index == 1 and line.startswith(b"\xef\xbb\xbf"):
            line = line[3:]
        for enc in ("utf-8", "cp1252"):
            try:
                text = line.decode(enc)
                break
            except UnicodeDecodeError:
                text = None
        if text is None:
            return False
        if stripped := text.strip():
            return stripped == "PVObject_=pvMeteo"
    return False


def load_meteo_header(met_path: Path, site_identity: str, site_body: list[str]) -> tuple[str, list[str]]:
    """Build PVObject_MeteoSimul=pvMeteo block lines from a workspace .MET header."""
    header_fields, embedded_site = [], []
    if _is_pvmeteo_file(met_path):
        segments, _ = read_object_prefix(met_path)
        sorted_entries = lambda sec: sorted(
            ((entry["line"], key, entry["value"]) for key, items in segments.get(sec, {}).items() for entry in items),
            key=lambda item: item[0],
        )
        header_fields = [(k, v) for _, k, v in sorted_entries("root") if k not in ("Comment", "Version")]
        embedded_site = [f"{k}={v}" for _, k, v in sorted_entries("SiteMet")]

    field_map = dict(header_fields)
    ordered_keys = [
        ("Flags", field_map.get("Flags", "$010084E1")),
        ("NomF", met_path.name),
        ("SiteM", field_map.get("SiteM") or site_identity),
        *((k, v) for k, v in header_fields if k not in ("Flags", "NomF", "SiteM")),
    ]
    site_lines = list(embedded_site) if embedded_site else list(site_body)
    return met_path.name, [
        "  PVObject_MeteoSimul=pvMeteo",
        *(f"    {k}={v}" for k, v in ordered_keys),
        "", "    PVObject_SiteMet=pvSite",
        *(f"      {line}" for line in site_lines),
        "    End of PVObject pvSite", "  End of PVObject pvMeteo",
    ]


_BUILTIN_BOOTSTRAP_METS = ("Geneva_MN90_SYN.MET", "Geneva_MN82_SYN.MET", "Geneva_MN81_SYN.MET")


def resolve_synthetic_bootstrap_met(workspace: Path | None, sit_name: str, *, cli_exe: Path | None = None) -> str:
    """Return a verified loadable .MET name so PVsystCLI loads the project before -s/-swg runs."""
    stem = Path(sit_name).stem
    if workspace is not None:
        meteo_dir = Path(workspace) / "Meteo"
        if meteo_dir.is_dir():
            for cand in (f"{stem}__SYN.MET", f"{stem}_SYN.MET", f"{stem}.MET"):
                cand_path = meteo_dir / cand
                if cand_path.is_file() and _is_pvmeteo_file(cand_path):
                    return cand
            for p in sorted(meteo_dir.iterdir(), key=lambda x: x.name.casefold()):
                if p.is_file() and p.suffix.lower() == ".met" and _is_pvmeteo_file(p):
                    return p.name
    if cli_exe is not None:
        cli_path = Path(cli_exe)
        dataro = cli_path.parent / "DataRO"
        if dataro.is_dir():
            from pvsyst_auto.native.profile import DEFAULT_PROFILE
            import re as _re
            pat = _re.compile(DEFAULT_PROFILE.data_ro_pattern, _re.I)
            dirs = [p for p in dataro.iterdir() if p.is_dir() and pat.fullmatch(p.name)]
            if not dirs:
                dirs = sorted((p for p in dataro.iterdir() if p.is_dir()), reverse=True)
            for sub in sorted(dirs, key=lambda x: x.name.casefold(), reverse=True):
                m_dir = sub / "Meteo"
                if not m_dir.is_dir():
                    continue
                for pref in _BUILTIN_BOOTSTRAP_METS:
                    if (m_dir / pref).is_file() and _is_pvmeteo_file(m_dir / pref):
                        return pref
                for p in sorted(m_dir.iterdir(), key=lambda x: x.name.casefold()):
                    if p.is_file() and p.suffix.lower() == ".met" and _is_pvmeteo_file(p):
                        return p.name
        if cli_path.is_file():
            raise FileNotFoundError(
                f"No loadable bootstrap .MET file found in workspace Meteo/ or {dataro} for synthetic weather preflight"
            )
    return _BUILTIN_BOOTSTRAP_METS[0]


def rebind_synthetic_meteo(
    store, project: str, site_name: str, csv_path: Path, result: dict, *, bootstrap_met: str = ""
) -> bool:
    """Verify and rebind PRJ/VC0 from bootstrap MET to the real synthetic .MET PVsystCLI generated."""
    from pvsyst_auto.results import fingerprint, read_native_csv_weather_data
    from pvsyst_auto.weather.preparation import declared_fields, inspect_met_calendar

    def _fail(reason: str) -> bool:
        result["synthetic_rebind_verified"] = False
        result.setdefault("warnings", []).append(
            f"Could not verify/rebind generated synthetic .MET for {site_name} ({reason}); "
            f"{project} may still reference bootstrap weather ({bootstrap_met or 'unknown'}) and must not be reused without rebinding."
        )
        return False

    try:
        generated = read_native_csv_weather_data(csv_path)
    except (ValueError, OSError) as exc:
        return _fail(str(exc))
    if not generated or not generated.lower().endswith(".met"):
        return _fail("CSV lacks a valid Weather data .MET header")
    try:
        met_path = workspace_file(store.workspace, "Meteo", generated, ".MET")
    except ValueError as exc:
        return _fail(str(exc))
    if not met_path.is_file():
        return _fail(f"generated MET {generated} not found in workspace Meteo/")
    if not _is_pvmeteo_file(met_path):
        return _fail(f"generated MET {met_path.name} is not a valid pvMeteo object")
    segments, _ = read_object_prefix(met_path)
    root_f = declared_fields(segments, "root", ("NomF", "NomFSource"))
    site_f = declared_fields(segments, "SiteMet", ("NomF",))
    nom_f = root_f.get("NomF") or []
    src_sit = root_f.get("NomFSource") or []
    emb_sit = site_f.get("NomF") or []
    if len(nom_f) != 1 or nom_f[0]["value"].casefold() != met_path.name.casefold():
        return _fail(f"MET {met_path.name} lacks a unique matching NomF header")
    if len(src_sit) != 1 or src_sit[0]["value"].casefold() != site_name.casefold():
        return _fail(f"MET {met_path.name} lacks a unique NomFSource matching {site_name}")
    if len(emb_sit) != 1 or emb_sit[0]["value"].casefold() != site_name.casefold():
        return _fail(f"MET {met_path.name} lacks a unique embedded SiteMet NomF matching {site_name}")
    cal = inspect_met_calendar(met_path, 1990)
    if cal["issues"] or cal.get("coverage") not in ("declared", "generic_reference"):
        return _fail("MET calendar invalid or unverified: " + "; ".join(cal["issues"] or [str(cal.get("coverage"))]))
    rebound = store.update_project_sources(project, site_name, met_path.name)
    clear_pending_synthetic_bootstrap(store.workspace, project)
    result.setdefault("transactions", []).append({"tool": "rebind_synthetic_meteo", "result": rebound})
    result["generated_meteo"] = met_path.name
    result["generated_meteo_sha256"] = fingerprint(met_path)
    result["synthetic_rebind_verified"] = True
    result["working_files"] = store.inspect_project(project)["files"]
    return True


def synthesize_meteo_from_site(met_name: str, site_identity: str, site_body: list[str], *, pas_accum: int = 60) -> list[str]:
    """Build PVObject_MeteoSimul=pvMeteo lines when no workspace .MET header is parsed yet."""
    safe_filename(met_name, ".MET")
    ident = _clean_text(site_identity, "site_identity")
    return [
        "  PVObject_MeteoSimul=pvMeteo", "    Flags=$010084E1", f"    NomF={met_name}", f"    SiteM={ident}",
        "    UsesPerez=True", "    IsSourceUt=False", "    HourShift=0", "    TimeShift=0",
        "    TimeShiftTotalMin=0", f"    PasAccum={pas_accum}", "", "    PVObject_SiteMet=pvSite",
        *(f"      {line}" for line in site_body), "    End of PVObject pvSite", "  End of PVObject pvMeteo",
    ]


def _normalize_azimuth(degrees: float) -> float:
    """Normalize PVsyst azimuth into [-180, 180] degrees (0 = equator-facing, west positive)."""
    value = ((degrees + 180.0) % 360.0) - 180.0
    value = 180.0 if abs(value + 180.0) < 1e-9 else value
    return 0.0 if abs(value) < 1e-9 else value


def _roof_plane_angles(mesh: dict) -> tuple[float, float]:
    """Return (tilt_deg, local_rotation_deg) for a planar upward-facing house roof mesh."""
    vertices, triangles, normals = mesh["vertices"], mesh["triangles"], []
    for a, b, c in triangles:
        va, vb, vc = vertices[a], vertices[b], vertices[c]
        ux, uy, uz = vb[0] - va[0], vb[1] - va[1], vb[2] - va[2]
        vx, vy, vz = vc[0] - va[0], vc[1] - va[1], vc[2] - va[2]
        nx, ny, nz = uy * vz - uz * vy, uz * vx - ux * vz, ux * vy - uy * vx
        if (length := math.hypot(nx, ny, nz)) <= _NORMAL_TOL:
            continue
        nx, ny, nz = nx / length, ny / length, nz / length
        normals.append((-nx, -ny, -nz) if nz < 0 else (nx, ny, nz))
    if not normals:
        raise ValueError(f"Roof mesh {mesh['name']!r} has no non-degenerate triangles")
    nx, ny, nz = normals[0]
    if nz <= _NORMAL_TOL:
        raise ValueError(f"Roof mesh {mesh['name']!r} is vertical and cannot host a PV plane")
    tilt_deg = round(math.degrees(math.acos(max(-1.0, min(1.0, nz)))), 6)
    return (0.0, 0.0) if tilt_deg < 1e-4 else (tilt_deg, round(math.degrees(math.atan2(nx, -ny)), 6))


def _inferred_roof_orientations(request: dict, entries: list, meshes: dict, has_explicit_oids: bool) -> list[dict]:
    """Derive plane orientations from the roof mesh named by each table."""
    oid_to_mesh: dict[int, dict] = {}
    for entry in entries:
        oid = entry.get("orientation_id") if has_explicit_oids else 1
        if type(oid) is not int or oid < 1:
            raise ValueError("Each table orientation_id must be a positive integer")
        if (mesh_name := entry.get("roof_mesh")) not in meshes:
            raise ValueError(f"Unknown roof_mesh {mesh_name!r} in layout")
        oid_to_mesh.setdefault(oid, meshes[mesh_name])
    ordered_oids = sorted(oid_to_mesh)
    anchor_tilt, anchor_rot = _roof_plane_angles(oid_to_mesh[ordered_oids[0]])
    anchor_azim = _finite(request.get("anchor_azimuth_deg", 0.0), "anchor_azimuth_deg", minimum=-180.0, maximum=180.0)
    orientations = []
    for oid in ordered_oids:
        tilt, rot = _roof_plane_angles(oid_to_mesh[oid])
        azim = anchor_azim if oid == ordered_oids[0] else _normalize_azimuth(anchor_azim - (rot - anchor_rot))
        orientations.append({"id": oid, "field_type": "FixedPlane", "tilt_deg": tilt, "azimuth_deg": azim})
    return orientations
