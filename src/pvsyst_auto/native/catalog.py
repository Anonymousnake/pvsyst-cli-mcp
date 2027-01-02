"""Read-only discovery of loose PVsyst files and nameplate-based component text."""

from collections.abc import Iterable, Iterator
from hashlib import sha256
import inspect
from math import ceil, exp, expm1, floor, isclose, isfinite, log, sqrt
import os
from pathlib import Path
import stat
from sys import float_info
from typing import NamedTuple

from .materialize import is_path_link


__all__ = (
    "discover_pvsyst_roots", "search_catalog", "resolve_component_path", "inspect_component_file",
    "normalize_nameplate", "build_pan_text", "build_ond_text", "build_btr_text",
)

_Roots = Iterable[str | Path] | None
_SUFFIXES = {
    "components": (".pan", ".ond", ".btr"),
    "modules": (".pan",), "inverters": (".ond",), "batteries": (".btr",),
    "sites": (".sit", ".met", ".csv"), "projects": (".prj",), "variants": (".vc?",),
}
_KINDS = {".pan": "module", ".ond": "inverter", ".btr": "battery", ".prj": "project", ".vc?": "variant"}
_COMPONENT_ROOTS = {"PAN": "pvModule", "OND": "pvGInverter", "BTR": "pvBattery"}
_SKIP = {"__pycache__", "node_modules", "venv", "cache", "pvmoduledb.csv", "inverterdb.csv"}
_PAN_FIELDS = {"pnom": "pmax_w", "voc": "voc_v", "isc": "isc_a", "vmp": "vmp_v", "imp": "imp_a"}
_OND_FIELDS = {
    "pnomconv": "pnom_kw", "pmaxout": "pmax_kw", "vmppmin": "vmin_mppt_v", "vmppmax": "vmax_mppt_v",
    "vabsmax": "vmax_abs_v", "voutconv": "vac_v", "efficmax": "efficiency_pct",
}


def _decode_text(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        return data.decode("utf-16")
    if b"\0" in data[:64]:
        return data.decode("utf-16-le")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("latin-1")


def _ini_roots(path: Path) -> Iterator[Path]:
    directory = False
    try:
        with path.open("rb") as stream:
            text = _decode_text(stream.read(1024 * 1024))
    except (OSError, UnicodeError):
        return
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("["):
            directory = line.casefold() in ("[directory]", "[system]")
        elif directory:
            key, _, value = line.partition("=")
            value = value.strip().strip('"').strip()
            if key.strip().casefold() == "datapath" and value:
                yield path.parent / os.path.expandvars(value)


def _local_roots() -> Iterator[Path]:
    if data := os.environ.get("PVSYST_DATA_PATH", "").strip().strip('"'):
        yield Path(data)
    if local := os.environ.get("LOCALAPPDATA"):
        for version in ("8.1", "8.0"):
            yield from _ini_roots(Path(local) / "PVsyst" / version / "Admin" / "PVsyst.ini")
    if profile := os.environ.get("USERPROFILE"):
        for folder in (Path(profile), Path(profile) / "Documents"):
            try:
                yield from sorted(folder.glob("PVsyst8.*_Data"), reverse=True)
            except OSError:
                continue
    if cli := os.environ.get("PVSYST_CLI"):
        yield Path(cli.strip('"')).parent / "DataRO" / "PVsyst8.1_Data"
    if programs := os.environ.get("ProgramFiles"):
        yield Path(programs) / "PVsyst8.1.7" / "DataRO" / "PVsyst8.1_Data"


def discover_pvsyst_roots(workspace_root: str | Path, *, extra_roots: _Roots = None) -> tuple[Path, ...]:
    """Existing roots in priority order. An explicit list replaces all machine discovery."""
    roots = {}
    candidates = _local_roots() if extra_roots is None else extra_roots
    for candidate in (workspace_root, *candidates):
        try:
            root = Path(candidate).resolve(strict=True)
            if root.is_dir():
                roots[root] = None
        except (OSError, RuntimeError, ValueError):
            continue
    return tuple(roots)


def _visible(name: str, info: os.stat_result, *, explicit: bool = False) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    # A supplied absolute path may cross a hidden parent such as AppData.
    if attributes & stat.FILE_ATTRIBUTE_HIDDEN and not (explicit and stat.S_ISDIR(info.st_mode)):
        return False
    return not name.startswith(".") and name.casefold() not in _SKIP and not is_path_link(info)


def _walk(folder: Path, depth: int = 4) -> Iterator[Path]:
    """Scan files first and never follow links, junctions or special files."""
    try:
        with os.scandir(folder) as entries:
            ordered = sorted(entries, key=lambda item: (item.name.casefold(), item.name))
    except OSError:
        return
    children = []
    for entry in ordered:
        try:
            info = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if not _visible(entry.name, info):
            continue
        if stat.S_ISREG(info.st_mode):
            yield Path(entry.path)
        elif depth and stat.S_ISDIR(info.st_mode):
            children.append(Path(entry.path))
    for child in children:
        yield from _walk(child, depth - 1)


def _files(roots: tuple[Path, ...], kind: str) -> Iterator[tuple[Path, str, Path]]:
    seen = set()
    for root in roots:
        for path in _walk(root):
            suffix = path.suffix.casefold()
            if len(suffix) == 4 and suffix.startswith(".vc"):
                suffix = ".vc?"
            if suffix not in _SUFFIXES[kind] or path in seen:
                continue
            if suffix == ".csv":
                folders = (root.name, *path.relative_to(root).parts[:-1])
                if not any(part.casefold() in ("meteo", "sites") for part in folders):
                    continue
            seen.add(path)
            yield path, _KINDS.get(suffix, "site"), root


def _field_owner(stack, key, value, expected) -> str | None:
    if key == "pvobject_" and (stack or value != expected):
        raise ValueError("unexpected component root type")
    if key.startswith("pvobject_") or value in ("TConverter", "TCubicProfile"):
        if len(stack) >= 64:
            raise ValueError("excessive component nesting")
        stack.append((key, value))
        return None
    if not stack or stack[-1][0] == "pvobject_":
        return ""
    if len(stack) > 2 or len(stack) == 2 and stack[0][0] != "pvobject_":
        return None
    if stack[-1] in (("pvobject_commercial", "pvCommercial"), ("converter", "TConverter"),
                     ("nbcyclemax", "TCubicProfile")):
        return stack[-1][0]
    return None


def _assignments(text: str, expected: str) -> Iterator[tuple[str, str, str]]:
    """Read direct ratings, commercial fields and battery cycle points."""
    stack = []
    closed = False
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if closed:
            raise ValueError("unexpected content after component")
        # Commercial assignments may also begin with "End of ".
        if line.startswith("End of ") and "=" not in line:
            closing = line.removeprefix("End of ").removeprefix("PVObject ")
            if not stack or stack.pop()[1] != closing:
                raise ValueError("unmatched component closing tag")
            closed = not stack and closing == expected
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = key.strip().casefold(), value.strip()
        if (owner := _field_owner(stack, key, value, expected)) is not None:
            yield owner, key, value
    if stack:
        raise ValueError("unclosed component object")


def _number(raw: str | None, *, count: bool = False, signed: bool = False, allow_zero: bool = False) -> float | int | None:
    if not raw or "_" in raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not isfinite(value) or (not signed and (value < 0 or value == 0 and not allow_zero)):
        return None
    if count:
        return int(value) if value.is_integer() else None
    return value


def _panel_parameters(root, commercial):
    values = {target: _number(root.get(key)) for key, target in _PAN_FIELDS.items()}
    values["width_m"] = _number(commercial.get("width") or root.get("largapp") or root.get("width"))
    values["length_m"] = _number(commercial.get("height") or root.get("longapp") or root.get("height"))
    values["cells_series"] = _number(root.get("ncels"), count=True)
    values["vmax_iec_v"] = _number(root.get("vmaxiec"))
    # MuISC and muVocSpec are mA and mV per degree, respectively.
    for field, key, reference in (("isc", "muisc", "isc_a"), ("voc", "muvocspec", "voc_v")):
        coefficient = _number(root.get(key), signed=True)
        base = values[reference]
        ratio = coefficient / base / 10 if coefficient is not None and base else None
        values[f"temp_coeff_{field}_pct_per_c"] = ratio if ratio is not None and isfinite(ratio) else None
    values["temp_coeff_pmax_pct_per_c"] = _number(root.get("mupmpreq") or root.get("mpmpp"), signed=True)
    if tech := root.get("technol"):
        values["technology"] = {"mtsimono": "Si-mono", "mtsipoly": "Si-poly"}.get(tech.casefold(), tech)
    if depth := _number(commercial.get("depth") or root.get("depth")):
        values["depth_m"] = depth
    for raw_key, target in (("pnomtollow", "pnom_tol_low_pct"), ("pnomtolup", "pnom_tol_up_pct")):
        if raw_key in root:
            values[target] = _number(root.get(raw_key), signed=True, allow_zero=True)
    return values


def _port_current(fields, trackers, fallback, *bases):
    main, secondary = set(), set()
    for base in bases:
        if base + "main" in fields:
            main.add(_number(fields[base + "main"]))
        if base + "sec" in fields:
            if base + "main" not in fields:
                return None, None
            secondary.add(_number(fields[base + "sec"]))
    if not main:
        return fallback, None
    if len(main) != 1 or len(secondary) > 1 or None in main | secondary:
        return None, None
    if trackers == 2 and secondary:
        return main.pop(), secondary.pop()
    return (main.pop(), None) if not secondary or main == secondary else (None, None)


def _inverter_inputs(root, trackers):
    total = _number(root.get("nbinputs"), count=True)
    main = _number(root.get("nbinputsmain"), count=True)
    secondary = _number(root.get("nbinputssec"), count=True)
    values = {"total_terminals": total} if total is not None else {}
    if trackers == 2 and "nbinputssec" in root:
        if main and secondary and ("nbinputs" not in root or total == main + secondary):
            values.update(terminals_per_mppt=main, terminals_secondary=secondary)
        else:
            values["terminals_per_mppt"] = None
    else:
        terminals = total // trackers if trackers and total and not total % trackers else None
        if main not in (None, terminals) or secondary not in (None, main):
            terminals = None
        values["terminals_per_mppt"] = terminals
    return values


def _inverter_parameters(root, converter):
    fields = {**root, **converter}
    values = {target: _number(fields.get(key)) for key, target in _OND_FIELDS.items()}
    trackers = _number(root.get("nbmppt"), count=True)
    values["mppt_count"] = trackers
    values.update(_inverter_inputs(root, trackers))
    # IDCMax is a device limit. Multiple trackers need their own declared rating.
    device = _number(fields.get("idcmax")) or _number(fields.get("imaxdc") or fields.get("i_mp"))
    short = _number(fields.get("iscmax") or fields.get("i_sc"))
    for key, fallback, bases in (("imax_mppt", device if trackers == 1 else None, ("imax", "imaxdc", "idcmax")),
                                 ("isc_max_mppt", short, ("iscmax",))):
        main, secondary = _port_current(fields, trackers, fallback, *bases)
        values[key + "_a"] = main
        if secondary is not None:
            values[key + "_secondary_a"] = secondary
    if device is not None:
        values["imax_total_a"] = device
    for key, name in (("pseuil", "p_seuil_w"), ("efficeuro", "effic_euro_pct")):
        if key in fields:
            values[name] = _number(fields[key])
    if "night_loss" in fields:
        values["night_loss_w"] = _number(fields["night_loss"], allow_zero=True)
    return values


def _cycle_life(curve):
    """DureeVie20 is calendar life in years. NbCycleMax uses depth of discharge in percent."""
    count = _number(curve.get("nptseff"), count=True)
    for i in range(1, min(count or 11, 11) + 1):
        depth, _, cycles = (curve.get(f"point_{i}") or "").partition(",")
        if _number(depth) == 80:
            return _number(cycles, count=True)


def _battery_parameters(root, commercial):
    cells = _number(root.get("ncellserie"), count=True)
    blocks = _number(root.get("nblockserie", "1"), count=True)
    parallel = _number(root.get("nblockparall", "1"), count=True)
    cell_v = _number(root.get("vnomcell"))
    capacity = _number(root.get("capnomc10")) or _number(root.get("caparef"))
    voltage = cell_v * (cells * blocks) if cell_v and cells and blocks else None
    energy = voltage * capacity * parallel / 1000 if voltage and capacity and parallel else None
    return dict(
        batt_technol=root.get("batttechnol") or commercial.get("batttechnol"),
        n_cells_s=cells, n_blocks_s=blocks, n_blocks_p=parallel,
        n_cells_p=_number(root.get("ncellparall", "1"), count=True),
        v_nom_cell_v=cell_v, capacity_ah=capacity,
        nominal_voltage_v=voltage if voltage and isfinite(voltage) else None,
        energy_kwh=energy if energy and isfinite(energy) else None,
        internal_resistance_ohm=_number(root.get("resinterne")),
        coulombic_efficiency=_number(root.get("effici")),
        max_charge_current_a=_number(root.get("imaxcharge")),
        max_discharge_current_a=_number(root.get("imaxdischarge")),
        soc_min=_number(root.get("socld"), allow_zero=True), soc_max=_number(root.get("soclg")),
        lifetime_years_20c=_number(root.get("dureevie20")),
    )


def _component_values(text: str, kind: str, warnings: list[str]) -> dict:
    expected = _COMPONENT_ROOTS[kind]
    fields = {"": {}, "pvobject_commercial": {}, "converter": {}, "nbcyclemax": {}}
    for owner, key, raw in _assignments(text, expected):
        group = fields[owner]
        if group.setdefault(key, raw) != raw:
            group[key] = None
            warnings.append(f"conflicting field: {key}")
    root, commercial = fields[""], fields["pvobject_commercial"]
    values = {
        "model": commercial.get("model", root.get("model")),
        "manufacturer": (commercial.get("manufacturer") or commercial.get("manufact")
                         or root.get("manufacturer") or root.get("manufact")),
    }
    data_source = commercial.get("datasource") or root.get("datasource")
    if data_source:
        values["data_source"] = data_source
    if kind == "PAN":
        values.update(_panel_parameters(root, commercial))
    elif kind == "OND":
        values.update(_inverter_parameters(root, fields["converter"]))
    else:
        values.update(_battery_parameters(root, commercial))
        values["cycle_life_80dod"] = _cycle_life(fields["nbcyclemax"])
    if not any(values.get(key) for key in ("model", "pmax_w", "pnom_kw", "capacity_ah")):
        raise ValueError("no recognizable component model or nominal rating")
    if not text.lstrip().startswith("PVObject_"):
        warnings.append("missing PVObject envelope")
    missing = [key for key, value in values.items() if value is None or value == ""]
    if missing:
        warnings.append("missing or invalid fields: " + ", ".join(missing))
    return values


def _read_component(path: Path) -> tuple[dict, bytes]:
    kind = path.suffix[1:].upper()
    if kind not in _COMPONENT_ROOTS:
        raise ValueError("expected a PAN, OND or BTR file")
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not _visible(path.name, info):
        raise ValueError("expected a regular component file")
    # Read once so the parsed fields and duplicate check always refer to the same bytes.
    with path.open("rb") as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError("component exceeds the 1 MiB inspection limit")
    text = _decode_text(data)
    if "\0" in text or "\ufffd" in text or "\ufeff" in text:
        raise ValueError("invalid component text")
    warnings = []
    values = _component_values(text, kind, warnings)
    details = dict(kind=kind, filename=path.name, path=str(path.absolute()), warnings=warnings, **values)
    return details, sha256(data).digest()


def inspect_component_file(path: Path) -> dict[str, object]:
    """Inspect a loose PAN, OND or BTR. Unavailable ratings are None and listed in warnings.

    Unreadable files raise OSError. Invalid envelopes and unsupported formats raise ValueError.
    """
    details, _ = _read_component(Path(path))
    return details


def _candidate(path: Path) -> tuple[dict, bytes] | None:
    try:
        return _read_component(path)
    except (OSError, ValueError):
        return None


def _summary(details: dict) -> dict:
    result = {key: details[key] for key in ("model", "manufacturer")}
    if details["kind"] == "PAN":
        result.update(rated_power_w=details["pmax_w"], voc_v=details["voc_v"], isc_a=details["isc_a"],
                      vmp_v=details["vmp_v"], imp_a=details["imp_a"])
    elif details["kind"] == "BTR":
        result.update((key, details[key]) for key in ("batt_technol", "nominal_voltage_v", "capacity_ah", "energy_kwh"))
    else:
        result.update(rated_power_kw=details["pnom_kw"], vmin_mppt_v=details["vmin_mppt_v"],
                      vmax_mppt_v=details["vmax_mppt_v"], vmax_abs_v=details["vmax_abs_v"],
                      mppt_count=details["mppt_count"])
    return result


def _reference(path: Path, root: Path, workspace: Path) -> tuple[str, str]:
    if path.is_relative_to(workspace):
        return "workspace", path.relative_to(workspace).as_posix()
    builtin = any(part.casefold() == "dataro" for part in root.parts)
    return ("pvsyst_builtin" if builtin else "pvsyst_user"), str(path)


def _catalog_matches(roots, kind, stem, words):
    seen = set()
    for path, category, root in _files(roots, kind):
        if stem and path.stem.casefold() != stem:
            continue
        summary = {}
        identity = None
        if category in ("module", "inverter", "battery"):
            candidate = _candidate(path)
            if candidate is None:
                continue
            details, digest = candidate
            identity = (category, digest)
            if identity in seen:
                continue
            summary = _summary(details)
        labels = (path.name, summary.get("model"), summary.get("manufacturer"))
        haystack = " ".join(filter(None, labels)).casefold()
        if all(word in haystack for word in words):
            if identity is not None:
                seen.add(identity)
            yield path, category, root, summary


def search_catalog(workspace_root: str | Path, kind: str, *, query: str | None = None,
                   project: str | None = None, extra_roots: _Roots = None, limit: int = 50) -> list[dict]:
    """Return loose files in root order. Catalog summaries are previews for selection."""
    if kind not in _SUFFIXES:
        raise ValueError("unsupported catalog kind")
    if type(limit) is not int or limit < 0:
        raise ValueError("limit must be a nonnegative integer")
    if not limit:
        return []
    workspace = Path(workspace_root).resolve()
    roots = discover_pvsyst_roots(workspace, extra_roots=extra_roots)
    words = (query or "").casefold().split()
    stem = Path(project).name.casefold().removesuffix(".prj") if project else None
    results = []
    for path, category, root, summary in _catalog_matches(roots, kind, stem, words):
        source, reference = _reference(path, root, workspace)
        results.append(dict(kind=category, name=path.name, source=source, path=reference, **summary))
        if len(results) == limit:
            break
    return results


def _direct_file(path: Path, base: Path) -> bool:
    if path == base:
        return False
    current = base
    try:
        for part in path.relative_to(base).parts:
            current /= part
            info = current.lstat()
            if not _visible(part, info, explicit=True):
                return False
        return stat.S_ISREG(info.st_mode)
    except (OSError, ValueError):
        return False


def _reference_files(path: Path, roots: tuple[Path, ...], kind: str) -> Iterator[Path]:
    if path.is_absolute():
        base = next((root for root in roots if path.is_relative_to(root)), Path(path.anchor))
        if _direct_file(path, base):
            yield path
    elif len(path.parts) > 1:
        for root in roots:
            if _direct_file(root / path, root):
                yield root / path
    else:
        for candidate, _, _ in _files(roots, kind):
            if candidate.name.casefold() == path.name.casefold():
                yield candidate


def resolve_component_path(workspace_root: str | Path, ref: str | Path, kind: str, *,
                           extra_roots: _Roots = None) -> Path:
    """Resolve exact paths, filenames or models. Report all distinct conflicting files."""
    aliases = {"pan": "modules", "module": "modules", "ond": "inverters", "inverter": "inverters",
               "btr": "batteries", "battery": "batteries"}
    kind = aliases.get(kind.casefold(), kind.casefold())
    if kind not in ("modules", "inverters", "batteries", "components"):
        raise ValueError("expected a module, inverter or battery kind")
    text = str(ref).strip()
    path = Path(text)
    if not text or ".." in path.parts:
        raise ValueError("invalid component reference")
    roots = discover_pvsyst_roots(workspace_root, extra_roots=extra_roots)
    by_file = path.is_absolute() or path.suffix.casefold() in _SUFFIXES["components"]
    if by_file:
        if path.suffix.casefold() not in _SUFFIXES[kind]:
            raise ValueError("component extension does not match the requested kind")
        files = _reference_files(path, roots, kind)
    else:
        files = (candidate for candidate, _, _ in _files(roots, kind))
    matches = {}
    for file in files:
        candidate = _candidate(file)
        if candidate is None:
            continue
        details, digest = candidate
        if by_file or (details["model"] or "").casefold() == text.casefold():
            matches.setdefault((details["kind"], digest), file)
    if not matches:
        raise FileNotFoundError(text)
    if len(matches) > 1:
        paths = "\n".join(map(str, matches.values()))
        raise ValueError(f"ambiguous component, select an absolute file path:\n{paths}")
    return next(iter(matches.values()))


# Thermal voltage per cell at 25 degC. The kernel uses a constant 1.12 eV silicon band gap.
_VT = 1.380649e-23 * 298.15 / 1.602176634e-19


def _positive(**ratings: float) -> None:
    for name, value in ratings.items():
        if type(value) not in (int, float) or not 0 < value <= float_info.max:
            raise ValueError(f"{name} must be a positive finite number")


def _bounded(name, value, low, high):
    if type(value) not in (int, float) or not low <= value <= high:
        raise ValueError(f"{name} must be a finite number in [{low}, {high}]")
    return float(value)


def _header(root: str, flags: str, model: str, manufacturer: str, source: str) -> str:
    for label in (model, manufacturer):
        if (type(label) is not str or not label.strip() or label != label.strip()
                or not label.isprintable() or "\ufffd" in label or label in ("TConverter", "TCubicProfile")):
            raise ValueError("supply a printable single-line model and manufacturer")
    if ";" in model:
        raise ValueError("model cannot contain ';' (PVsyst component name delimiter)")
    bom = "" if model.isascii() and manufacturer.isascii() else "\ufeff"
    return f"""{bom}PVObject_={root}
  Comment={manufacturer} {model}
  Version=8.1.7
  Flags={flags}
  PVObject_Commercial=pvCommercial
    Flags=$0041
    Manufacturer={manufacturer}
    Model={model}
    DataSource=Nameplate, {source}
"""


def _fit_series(voc, isc, vmp, imp, shunt):
    """Fit the three IV points and bisect RSerie until d(VI)/dV vanishes at MPP.

    Express the diode current relative to Voc to avoid large exponentials.
    peak = I0 exp(Voc/a), drop = I0 exp((Vmp + Imp Rs)/a), a = Gamma N kT/q.
    """
    low, high = 0.0, (voc - vmp) / imp
    for _ in range(48):
        series = (low + high) / 2
        short_gap = voc - isc * series
        gap = voc - vmp - imp * series
        peak = isc - short_gap / shunt
        # Correct for the small diode current at short circuit.
        for _ in range(3):
            drop = peak - imp + gap / shunt
            thermal = gap / log(peak / drop)
            peak = (isc - short_gap / shunt) / -expm1(-short_gap / thermal)
        conductance = drop / thermal + 1 / shunt
        residual = conductance * (vmp - imp * series) - imp
        if residual < 0:
            low = series
        else:
            high = series
    if abs(residual) <= imp * 1e-7:
        return series, thermal, drop


def _temperature_fit(gamma, cells, series, shunt, photocurrent, saturation, mu_isc, power, mu_pmp):
    """Fit the 25 to 50 degC power coefficient using the silicon saturation law."""
    def peak(change, rate):
        temperature = 298.15 + change
        ideality = gamma + change * rate
        thermal = ideality * cells * _VT * temperature / 298.15
        dark = saturation * (temperature / 298.15) ** 3 * exp(1.12 * change / (ideality * _VT * temperature))
        light = photocurrent + mu_isc * change
        if light <= 0:
            raise ValueError("nonpositive photocurrent at the reference temperatures")
        # Solve dP/dU = 0 in junction voltage U = V + I RSerie.
        low, high = 0.0, thermal * log(1 + light / dark)
        for _ in range(44):
            voltage = (low + high) / 2
            diode = dark * exp(voltage / thermal)
            current = light + dark - diode - voltage / shunt
            conductance = diode / thermal + 1 / shunt
            if current > conductance * (voltage - 2 * current * series):
                low = voltage
            else:
                high = voltage
        return (voltage - current * series) * current

    # Stay within the ideality range at 0, 25, 50 and 70 degC.
    low = max(-0.004, (0.5 - gamma) / 45, (gamma - 3) / 25)
    high = min(0.004, (3 - gamma) / 45, (gamma - 0.5) / 25)
    target = power * (1 + mu_pmp / 4)
    for _ in range(32):
        rate = (low + high) / 2
        warm = peak(25, rate)
        if warm < target:
            low = rate
        else:
            high = rate
    if abs(warm - target) > power * 1e-5 or not peak(-25, rate) > power > warm > peak(45, rate) > 0:
        raise ValueError("temperature coefficients outside the silicon diode model")
    return rate


def _diode(voc, isc, vmp, imp, cells, mu_isc, mu_pmp):
    """STC alone underdetermines RShunt. Prefer silicon ideality near one."""
    best = None
    # Vary the fraction of the Isc - Imp gap attributed to shunt leakage.
    for fraction in (0.2, 0.1, 0.05, 0.01, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9):
        shunt = vmp / ((isc - imp) * fraction)
        fit = _fit_series(voc, isc, vmp, imp, shunt)
        if fit is None:
            continue
        series, thermal, drop = fit
        gamma = thermal / (cells * _VT)
        if not 0.5 < gamma < 3 or voc / thermal > 250:
            continue
        if best is None or abs(gamma - 1) < abs(best[0] - 1):
            best = gamma, series, shunt, drop, thermal
    if best is None:
        raise ValueError("cannot fit a silicon diode to these STC ratings and cell count")
    gamma, series, shunt, drop, thermal = best
    junction = vmp + imp * series
    saturation = drop * exp(-junction / thermal)
    photocurrent = imp + junction / shunt + drop - saturation
    mu_gamma = _temperature_fit(gamma, cells, series, shunt, photocurrent, saturation,
                                mu_isc, vmp * imp, mu_pmp)
    return gamma, series, shunt, mu_gamma


def _silicon_parameters(cells_in_series, cells_in_parallel, bifaciality, voc_coefficient, power_coefficient):
    if type(cells_in_series) is not int or not 1 <= cells_in_series <= 500:
        raise ValueError("cells_in_series must be an integer in 1..500")
    if type(cells_in_parallel) is not int or cells_in_parallel not in (1, 2):
        raise ValueError("use one series string or two parallel half-cell strings")
    if type(bifaciality) not in (float, int) or not 0 <= bifaciality <= 1:
        raise ValueError("bifaciality must be a ratio in 0..1")
    for coefficient in (voc_coefficient, power_coefficient):
        if type(coefficient) not in (float, int) or not -float_info.max <= coefficient < 0:
            raise ValueError("Voc and Pmax temperature coefficients must be negative and finite")


# PVsyst 8.1 calls the uncoated glass model FresnelSmooth.
_IAM_ANGLES = (0, 30, 50, 60, 70, 75, 80, 85, 90)
_IAM_FACTORS = {
    "FresnelAR": (1, 0.99896, 0.98727, 0.96252, 0.89160, 0.81433, 0.67885, 0.43754, 0),
    "Fresnel": (1, 0.99835, 0.98106, 0.94763, 0.86159, 0.77590, 0.63572, 0.40195, 0),
}


def _iam_points(profile):
    """PVsyst reserves nine slots, with NPtsEff selecting the active points."""
    if not isinstance(profile, (list, tuple)) or not 2 <= len(profile) <= 9:
        raise ValueError("iam_profile requires 2 to 9 [angle_deg, factor] pairs")
    points = []
    previous = -1
    for pair in profile:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError("expected an iam_profile [angle_deg, factor] pair")
        angle, factor = pair
        if type(angle) not in (int, float) or not 0 <= angle <= 90 or angle <= previous:
            raise ValueError("iam_profile angles must increase strictly from 0 to 90 degrees")
        if type(factor) not in (int, float) or not 0 <= factor <= 1:
            raise ValueError("iam_profile factors must be in [0, 1]")
        points.append(f"{angle},{factor}")
        previous = angle
    if profile[0][0] != 0 or previous != 90:
        raise ValueError("iam_profile must include 0 and 90 degrees")
    return points


def _iam_block(mode, profile):
    if type(mode) is not str or mode not in _IAM_FACTORS:
        raise ValueError("iam_mode must be FresnelAR or Fresnel")
    if profile is None:
        points = [f"{angle:.1f},{factor:.5f}" for angle, factor in zip(_IAM_ANGLES, _IAM_FACTORS[mode])]
        settings = f"""IAMMode={"FresnelSmooth" if mode == "Fresnel" else mode}
    N_Glass=1.526
    N_EVA=1.490
    N_ARCoating=1.290
    DGlass=4.00
    DArCoating=0.100"""
    else:
        points = _iam_points(profile)
        settings = "IAMMode=UserProfile"
    slots = points + ["0,0"] * (9 - len(points))
    rows = "\n".join(f"      Point_{i}={point}" for i, point in enumerate(slots, 1))
    return f"""  PVObject_IAM=pvIAM
    Flags=$00
    {settings}
    IAMProfile=TCubicProfile
      NPtsMax=9
      NPtsEff={len(points)}
      LastCompile=$B18D
      Mode=3
{rows}
    End of TCubicProfile
  End of PVObject pvIAM"""


_Matrix = list[list[float | None]] | tuple[tuple[float | None, ...], ...]


def _matrix_points(matrix: _Matrix) -> list[tuple[float, float, float, float | None, float | None]]:
    if not isinstance(matrix, (list, tuple)) or not 3 <= len(matrix) <= 200:
        raise ValueError("iec61853_matrix requires 3..200 operating points")
    points = []
    for row in matrix:
        if not isinstance(row, (list, tuple)) or not 3 <= len(row) <= 5:
            raise ValueError("expected an iec61853_matrix row [G, T, Pmp, Vmp?, Imp?]")
        sun, temp, power, voltage, current = (*row, None, None)[:5]
        sun = _bounded("G", sun, 20, 1500)
        temp = _bounded("T", temp, -40, 100)
        _positive(Pmp=power)
        if voltage is not None:
            _positive(Vmp=voltage)
        if current is not None:
            _positive(Imp=current)
        points.append((sun, temp, float(power), None if voltage is None else float(voltage),
                       None if current is None else float(current)))
    return points


def _pan_parameters(voc, isc, vmp, imp, cells, mu_isc, mu_pmp, low_light, matrix):
    if matrix is not None:
        if low_light is not None:
            raise ValueError("Choose either rel_eff_200_pct or iec61853_matrix, not both")
        points = _matrix_points(matrix)
        from .kernel import fit_single_diode_iec61853_lm_rs

        params, _, _, converged, _ = fit_single_diode_iec61853_lm_rs(
            voc, isc, vmp, imp, cells, mu_isc, points, mu_pmp_pct_per_c=mu_pmp)
        series, shunt, rp_0, rp_exp, gamma, mu_gamma, _ = params
        if not converged:
            raise ValueError("IEC 61853 calibration did not converge")
        if not (all(map(isfinite, params)) and series >= 0 and rp_0 >= shunt > 0
                and 0 <= rp_exp <= 20 and 0.4 <= gamma <= 3.5):
            raise ValueError("invalid IEC 61853 diode parameters")
        return series, shunt, rp_0, rp_exp, gamma, mu_gamma, "IEC 61853 calibrated"

    gamma, series, shunt, mu_gamma = _diode(voc, isc, vmp, imp, cells, mu_isc, mu_pmp)
    rp_0, rp_exp = 4 * shunt, 5.5
    _positive(shunt=shunt, shunt_zero=rp_0)
    source = "estimated"
    if low_light is not None:
        target = _bounded("rel_eff_200_pct", low_light, -15, 5)
        from .kernel import calibrate_low_light_200_rs, calibrate_mu_gamma_rs

        gamma, series, i0_ref, _, _ = calibrate_low_light_200_rs(
            target, voc, isc, vmp, imp, cells, shunt, rp_0, rp_exp, mu_isc)
        mu_gamma, _ = calibrate_mu_gamma_rs(
            mu_pmp, voc, isc, cells, gamma, series, shunt, rp_0, rp_exp, i0_ref, mu_isc)
        if not (0.4 < gamma < 3.5 and isfinite(mu_gamma)):
            raise ValueError("invalid low-light diode parameters")
        source = "low-light 200 W/m2 calibrated"
    _positive(series=series)
    return series, shunt, rp_0, rp_exp, gamma, mu_gamma, source


_PAN_TECHNOLOGIES = {
    "si-mono": "mtSiMono", "mtsimono": "mtSiMono", "mono": "mtSiMono",
    "si-poly": "mtSiPoly", "mtsipoly": "mtSiPoly", "poly": "mtSiPoly",
}


def build_pan_text(model: str, manufacturer: str, pmax_w: float, voc_v: float, isc_a: float,
                   vmp_v: float, imp_a: float, length_m: float, width_m: float, *,
                   cells_in_series: int = 72, temp_coeff_voc_pct_per_c: float = -0.26,
                   temp_coeff_isc_pct_per_c: float = 0.045, temp_coeff_pmax_pct_per_c: float = -0.30,
                   vmax_iec_v: float = 1500.0, bifaciality: float = 0.0, cells_in_parallel: int = 1,
                   technology: str = "Si-mono", depth_m: float = 0.035,
                   pnom_tol_low_pct: float = 0.0, pnom_tol_up_pct: float = 0.0,
                   iam_mode: str = "FresnelAR", iam_profile: list[list[float] | tuple[float, float]] | None = None,
                   rel_eff_200_pct: float | None = None, iec61853_matrix: _Matrix | None = None) -> str:
    """Fit a crystalline-silicon PAN. Explicit IAM points override the selected glass curve."""
    if type(technology) is not str or technology.strip().casefold() not in _PAN_TECHNOLOGIES:
        raise ValueError("technology must be Si-mono or Si-poly")
    technol = _PAN_TECHNOLOGIES[technology.strip().casefold()]
    iam = _iam_block(iam_mode, iam_profile)
    _positive(pmax_w=pmax_w, voc_v=voc_v, isc_a=isc_a, vmp_v=vmp_v, imp_a=imp_a,
              length_m=length_m, width_m=width_m, depth_m=depth_m, vmax_iec_v=vmax_iec_v,
              mu_isc=temp_coeff_isc_pct_per_c)
    low_tol = _bounded("pnom_tol_low_pct", pnom_tol_low_pct, -10.0, 15.0)
    up_tol = _bounded("pnom_tol_up_pct", pnom_tol_up_pct, low_tol, 15.0)
    _silicon_parameters(cells_in_series, cells_in_parallel, bifaciality,
                        temp_coeff_voc_pct_per_c, temp_coeff_pmax_pct_per_c)
    if not (voc_v / 2 < vmp_v < voc_v <= vmax_iec_v and isc_a / 2 < imp_a < isc_a):
        raise ValueError("invalid silicon STC voltage or current ratings")
    if abs(vmp_v * imp_a - pmax_w) > 0.01 * pmax_w:
        raise ValueError("Pmax and Vmp * Imp must agree within 1 percent")
    mu_isc = isc_a * temp_coeff_isc_pct_per_c / 100
    mu_voc = voc_v * temp_coeff_voc_pct_per_c * 10
    _positive(mu_isc_ma=mu_isc * 1000, voc_drop_mv=-mu_voc)
    try:
        series, shunt, rp_0, rp_exp, gamma, mu_gamma, source = _pan_parameters(
            voc_v, isc_a, vmp_v, imp_a, cells_in_series, mu_isc, temp_coeff_pmax_pct_per_c,
            rel_eff_200_pct, iec61853_matrix)
    except ArithmeticError as error:
        raise ValueError("unrepresentable silicon diode parameters") from error
    flags = "$00800000" if bifaciality else "$00"
    header = _header("pvModule", flags, model, manufacturer, f"{source} silicon diode parameters")
    return header + f"""    Width={width_m:.12g}
    Height={length_m:.12g}
    Depth={depth_m:.12g}
  End of PVObject pvCommercial
  Technol={technol}
  NCelS={cells_in_series}
  NCelP={cells_in_parallel}
  NDiode=3
  SubModuleLayout={"slTwinHalfCells" if cells_in_parallel == 2 else "slInLength"}
  LargApp={width_m:.12g}
  LongApp={length_m:.12g}
  GRef=1000
  TRef=25.0
  PNom={pmax_w:.12g}
  PNomTolLow={low_tol:.2f}
  PNomTolUp={up_tol:.2f}
  Absorb=0.900
  BifacialityFactor={bifaciality:.12g}
  VMaxIEC={vmax_iec_v:.12g}
  ISC={isc_a:.12g}
  Voc={voc_v:.12g}
  Imp={imp_a:.12g}
  Vmp={vmp_v:.12g}
  MuISC={mu_isc * 1000:.12g}
  muVocSpec={mu_voc:.12g}
  muPmpReq={temp_coeff_pmax_pct_per_c:.12g}
  RShunt={shunt:.12g}
  Rp_0={rp_0:.12g}
  Rp_Exp={rp_exp:.12g}
  RSerie={series:.12g}
  Gamma={gamma:.12g}
  muGamma={mu_gamma:.12g}
{iam}
End of PVObject pvModule
"""


def _cubic_profile(name, points, indent="    "):
    rows = [f"{indent}{name}=TCubicProfile", f"{indent}  NPtsMax=11", f"{indent}  NPtsEff={len(points)}",
            f"{indent}  LastCompile=$008D", f"{indent}  Mode=1"]
    rows.extend(f"{indent}  Point_{i}={x:.17g},{y:.17g}" for i, (x, y) in enumerate(points, 1))
    rows.extend(f"{indent}  Point_{i}=0,0" for i in range(len(points) + 1, 12))
    return "\n".join((*rows, f"{indent}End of TCubicProfile"))


_Voltages = list[float] | tuple[float, ...]
_CurvePoint = list[float] | tuple[float, float]
_EfficiencyCurve = list[_CurvePoint] | tuple[_CurvePoint, ...]
_VOLTAGE_PROFILES = ("ProfilPIOV1", "ProfilPIOV2", "ProfilPIOV3")
# Fraction of rated AC output, relative efficiency, European weighting.
_LOADS = ((0.03, 0.935, 0), (0.05, 0.965, 0.03), (0.10, 0.98, 0.06),
          (0.20, 0.993, 0.13), (0.30, 0.998, 0.10), (0.50, 1.0, 0.48))


def _ond_curve(maximum, threshold, efficiency, euro):
    """Shift the Mode 1 loads when startup exceeds the first input. Keep PMaxOUT exact."""
    peak = efficiency / 100
    gap = max(0.001, (efficiency - euro) / 100)
    scale = min(1, peak / 0.98)
    loads = ((0.03, 0.85, 4.5), (0.05, 0.88, 3), (0.10, 0.92, 1.6), (0.20, 0.94, 0.6),
             (0.30, 0.95, 0.2), (0.50, 0.98, 0), (1.00, 0.94, 0.4))
    ratios = [(load, min(peak, max(minimum * scale, peak - drop * gap))) for load, minimum, drop in loads]
    start = round(threshold)
    full = maximum / ratios[-1][1]
    end = max(start + len(loads), round(full), ceil(maximum / peak))
    shifted = end * ratios[0][0] <= start + 1
    offset = start if shifted else 0
    span = max(len(loads), ceil(start + full) - start) if shifted else end
    points = [(start, 0)]
    for load, ratio in ratios[:-1]:
        pin = max(points[-1][0] + 1, round(offset + span * load))
        cap = floor(pin * peak + 1e-9)
        target = round((pin - offset) * ratio)
        if shifted or pin < start * 5:
            target = min(target, max(1, floor((pin - start) * peak + 1e-9)))
        points.append((pin, max(points[-1][1] + 1, min(cap, target))))
    # Rounding the DC input must not move the AC endpoint above or below PMaxOUT.
    points.append((offset + span, maximum))
    return points


def _check_curve(tag, points, threshold, efficiency):
    if not isinstance(points, (list, tuple)) or not 4 <= len(points) <= 11:
        raise ValueError(f"{tag} requires 4..11 [p_in_w, p_out_w] pairs")
    previous_in, previous_out = -1, 0
    for pair in points:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise ValueError(f"{tag} requires [p_in_w, p_out_w] pairs")
        pin, pout = pair
        _bounded("p_in_w", pin, 0, float_info.max)
        _bounded("p_out_w", pout, 0, pin)
        if pin <= previous_in or pout < previous_out:
            raise ValueError(f"{tag} requires increasing input and non-decreasing output")
        if pout and (pin < threshold or pout / pin * 100 > efficiency + 0.05):
            raise ValueError(f"{tag} violates PSeuil or EfficMaxV")
        previous_in, previous_out = pin, pout
    if not previous_out:
        raise ValueError(f"{tag} requires positive AC output")


def _voltage_ratings(efficiency, euro, window, voltages, peaks, euros):
    low, high, absolute = window
    if voltages is None:
        voltages = (low, low + (high - low) / 2, high)
    if peaks is None:
        peaks = (max(50, efficiency - 0.35), efficiency, max(50, efficiency - 0.45))
    for name, values in (("VNomEff", voltages), ("EfficMaxV", peaks), ("EfficEuroV", euros)):
        if values is not None and (not isinstance(values, (list, tuple)) or len(values) != 3):
            raise ValueError(f"{name} requires three values")
    v1, v2, v3 = (_bounded("VNomEff", v, low, absolute) for v in voltages)
    if not round(v1, 1) < round(v2, 1) < round(v3, 1):
        raise ValueError("three_voltage_voltages must increase strictly at 0.1 V resolution")
    peaks = [_bounded("EfficMaxV", peak, 50, 100) for peak in peaks]
    if euros is None:
        gap = max(0.1, efficiency - euro)
        euros = [round(max(50, peak - gap), 2) for peak in peaks]
    for value, peak in zip(euros, peaks):
        _positive(EfficEuroV=value)
        if value > peak:
            raise ValueError("each EfficEuroV must be at most its EfficMaxV")
    return (v1, v2, v3), peaks, euros


def _three_voltages(maximum, threshold, efficiency, euro, window, voltages, peaks, euros, curves):
    (v1, v2, v3), peaks, euros = _voltage_ratings(efficiency, euro, window, voltages, peaks, euros)
    if curves is None:
        curves = {}
    if not isinstance(curves, dict) or curves.keys() - set(_VOLTAGE_PROFILES):
        raise ValueError("three_voltage_curves accepts ProfilPIOV1, ProfilPIOV2 and ProfilPIOV3")
    rows = [f"    VNomEff={v1:.1f},{v2:.1f},{v3:.1f},",
            "    EfficMaxV=" + "".join(f"{peak:.3f}," for peak in peaks),
            "    EfficEuroV=" + "".join(f"{value:.3f}," for value in euros)]
    profiles = {}
    for tag, peak, weighted in zip(_VOLTAGE_PROFILES, peaks, euros):
        if tag in curves:
            points = curves[tag]
            _check_curve(tag, points, threshold, peak)
        else:
            points = _ond_curve(maximum, threshold, peak, weighted)
        profiles[tag] = points
        rows.append(_cubic_profile(tag, points))
    source = "three-voltage efficiency curves" if curves else "estimated three-voltage efficiency curves"
    return profiles["ProfilPIOV2"], "\n".join(rows), source


def _efficiency_profile(nominal, maximum, efficiency, euro, threshold, window, voltage_inputs):
    threshold = 0.00475 * nominal if threshold is None else threshold
    peak = efficiency / 100
    _positive(p_seuil_w=threshold, full_efficiency=peak * 0.995)
    _positive(maximum_input=maximum / (peak * 0.995))
    if threshold >= nominal * 0.25:
        raise ValueError("p_seuil_w must be below 25% of nominal power")
    weighted = euro
    if euro is None:
        full_load = 1 - 0.005 * (0.5 * nominal) / (maximum - 0.5 * nominal)
        weighted = efficiency * (sum(ratio * weight for _, ratio, weight in _LOADS) + 0.20 * full_load)
    else:
        _bounded("effic_euro_pct", euro, 50, efficiency)
    three = any(value is not None for value in voltage_inputs)
    source = "estimated efficiency curve"
    if three:
        points, extra, source = _three_voltages(maximum, threshold, efficiency, weighted, window, *voltage_inputs)
        profile = "    HasdefaultPThresh=True\n" + _cubic_profile("ProfilPIO", points) + "\n" + extra
    elif euro is not None or threshold >= nominal * 0.03 / (peak * 0.935):
        points = _ond_curve(maximum, threshold, efficiency, weighted)
        profile = _cubic_profile("ProfilPIO", points)
    else:
        points = [(threshold, 0)]
        for load, ratio, _ in _LOADS:
            watts = nominal * load
            points.append((watts / (peak * ratio), watts))
        points.append((maximum / (peak * 0.995), maximum))
        rows = "\n".join(f"      Point_{i}={pin:.12g},{pout:.12g}" for i, (pin, pout) in enumerate(points, 1))
        profile = f"""    ProfilPIO=TCubicProfile
      NPtsMax=11
      NPtsEff=8
      Mode=1
{rows}
    End of TCubicProfile"""
    best_input, _ = max((pair for pair in points if pair[0]), key=lambda pair: pair[1] / pair[0])
    return (0x1560 if three else 0x0570), source, f"""    PSeuil={threshold:.12g}
    EfficMax={efficiency:.12g}
    EfficEuro={weighted:.12g}
    PInEffMax={best_input:.12g}
    PThreshEff={threshold * 0.5 if three else threshold:.12g}
{profile}"""


def _converter_limits(flags, pnom, pmax, nominal, maximum, first, power, absolute, final, tan_min, tan_max):
    _bounded("tp_nom_c", nominal, -float_info.max, float_info.max)
    _bounded("tp_max_c", maximum, -float_info.max, float_info.max)
    first = nominal + 10 if first is None else _bounded("tp_lim1_c", first, nominal, float_info.max)
    if pmax > pnom and maximum < nominal:
        flags |= 0x00040000
    rows = [f"    TPNom={nominal:.1f}", f"    TPMax={maximum:.1f}", f"    TPLim1={first:.1f}"]
    if any(value is not None for value in (power, absolute, final)):
        flags |= 0x00080000
        absolute = first + 10 if absolute is None else _bounded("tp_lim_abs_c", absolute, first, float_info.max)
        power = 0.85 * pnom if power is None else _bounded("p_lim1_kw", power, 0, pnom)
        final = min(power, 0.5 * pnom) if final is None else _bounded("p_lim_abs_kw", final, 0, power)
        rows.extend((f"    TPLimAbs={absolute:.1f}", f"    PLim1={power:.3f}", f"    PLimAbs={final:.3f}"))
    if tan_min is not None:
        rows.append(f"    TanPhiMin={_bounded('tan_phi_min', tan_min, -1.5, 1.5):.12g}")
    if tan_max is not None:
        lower = -1.5 if tan_min is None else tan_min
        rows.append(f"    TanPhiMax={_bounded('tan_phi_max', tan_max, lower, 1.5):.12g}")
    flag_text = f"${flags:08X}" if flags > 0xFFFF else f"${flags:04X}"
    return flag_text, "\n".join(rows)


def _ond_inputs(trackers, terminals, operating, short, sec_terms, sec_imax, sec_isc):
    if sec_terms is None and sec_imax is None and sec_isc is None:
        total = terminals * trackers
        _positive(total_inputs=total)
        return operating * trackers, f"""  NbInputs={total}
  NbMPPT={trackers}
  IMaxMain={operating:.12g}
  IscMax={short:.12g}"""
    if trackers != 2:
        raise ValueError("secondary MPPT ratings require mppt_count == 2")
    sec_terms = terminals if sec_terms is None else sec_terms
    sec_imax = operating if sec_imax is None else sec_imax
    sec_isc = sec_imax if sec_isc is None else sec_isc
    if type(sec_terms) is not int or sec_terms < 1:
        raise ValueError("terminals_secondary must be a positive integer")
    _positive(total_inputs=terminals + sec_terms, imax_mppt_secondary_a=sec_imax, isc_max_mppt_secondary_a=sec_isc)
    if sec_isc < sec_imax:
        raise ValueError("isc_max_mppt_secondary_a must cover imax_mppt_secondary_a")
    return operating + sec_imax, f"""  NbInputs={terminals + sec_terms}
  NbMPPT=2
  NbInputsMain={terminals}
  NbInputsSec={sec_terms}
  IMaxMain={operating:.12g}
  IMaxSec={sec_imax:.12g}
  IscMaxMain={short:.12g}
  IscMaxSec={sec_isc:.12g}"""


def build_ond_text(model: str, manufacturer: str, pnom_kw: float, *, pmax_kw: float | None = None,
                   vmin_mppt_v: float, vmax_mppt_v: float, vmax_abs_v: float, imax_mppt_a: float,
                   isc_max_mppt_a: float | None = None, mppt_count: int = 1,
                   terminals_per_mppt: int | None = None, imax_mppt_secondary_a: float | None = None,
                   isc_max_mppt_secondary_a: float | None = None, terminals_secondary: int | None = None,
                   vac_v: float = 400.0, efficiency_pct: float = 98.5, phases: int = 3,
                   effic_euro_pct: float | None = None, p_seuil_w: float | None = None, night_loss_w: float = 3.0,
                   tan_phi_min: float | None = None, tan_phi_max: float | None = None,
                   three_voltage_voltages: _Voltages | None = None, three_voltage_effic_max: _Voltages | None = None,
                   three_voltage_effic_euro: _Voltages | None = None,
                   three_voltage_curves: dict[str, _EfficiencyCurve] | None = None,
                   tp_nom_c: float = 50.0, tp_max_c: float = 60.0, tp_lim1_c: float | None = None,
                   p_lim1_kw: float | None = None, tp_lim_abs_c: float | None = None,
                   p_lim_abs_kw: float | None = None) -> str:
    """Generate an OND with uniform MPPTs or a main and secondary tracker.

    Without a separate short-circuit limit, conservatively cap it at the operating limit.
    """
    maximum = pnom_kw if pmax_kw is None else pmax_kw
    short = imax_mppt_a if isc_max_mppt_a is None else isc_max_mppt_a
    _positive(pnom_kw=pnom_kw, pmax_kw=maximum, vmin_mppt_v=vmin_mppt_v, vmax_mppt_v=vmax_mppt_v,
              vmax_abs_v=vmax_abs_v, imax_mppt_a=imax_mppt_a, isc_max_mppt_a=short, vac_v=vac_v,
              efficiency_pct=efficiency_pct)
    if type(mppt_count) is not int or mppt_count < 1:
        raise ValueError("MPPT and terminal counts must be positive integers")
    if terminals_per_mppt is None:
        terminals_per_mppt = max(2, ceil(imax_mppt_a / 5.0)) if (mppt_count == 1 and imax_mppt_a >= 100) else 2
    if type(terminals_per_mppt) is not int or terminals_per_mppt < 1:
        raise ValueError("MPPT and terminal counts must be positive integers")
    if type(phases) is not int or phases not in (1, 3):
        raise ValueError("specify one or three phases")
    if not vmin_mppt_v < vmax_mppt_v <= vmax_abs_v:
        raise ValueError("invalid MPPT voltage window")
    if maximum < pnom_kw or short < imax_mppt_a or efficiency_pct > 100:
        raise ValueError("invalid inverter power, current or efficiency")
    night_loss_w = _bounded("night_loss_w", night_loss_w, 0, float_info.max)
    _positive(mppt_count=mppt_count)
    dc_limit, inputs = _ond_inputs(mppt_count, terminals_per_mppt, imax_mppt_a, short,
                                   terminals_secondary, imax_mppt_secondary_a, isc_max_mppt_secondary_a)
    ac_current = pnom_kw * 1000 / (sqrt(phases) * vac_v)
    _positive(dc_limit=dc_limit, ac_current=ac_current)
    flags, source, profile = _efficiency_profile(
        pnom_kw * 1000, maximum * 1000, efficiency_pct, effic_euro_pct, p_seuil_w,
        (vmin_mppt_v, vmax_mppt_v, vmax_abs_v),
        (three_voltage_voltages, three_voltage_effic_max, three_voltage_effic_euro, three_voltage_curves))
    flag_text, limits = _converter_limits(flags, pnom_kw, maximum, tp_nom_c, tp_max_c, tp_lim1_c, p_lim1_kw,
                                          tp_lim_abs_c, p_lim_abs_kw, tan_phi_min, tan_phi_max)
    if isc_max_mppt_a is None:
        source += ", short-circuit limit assumed equal to operating limit"
    header = _header("pvGInverter", flag_text, model, manufacturer, source)
    return header + f"""  End of PVObject pvCommercial
  Transfo=Without
  Converter=TConverter
    PNomConv={pnom_kw:.12g}
    PMaxOUT={maximum:.12g}
    VOutConv={vac_v:.12g}
    VMppMin={vmin_mppt_v:.12g}
    VMPPMax={vmax_mppt_v:.12g}
    VAbsMax={vmax_abs_v:.12g}
    FResNorm=3.00
    ModeOper=MPPT
    CompPMax=Lim
    CompVMax=Lim
    MonoTri={"Tri" if phases == 3 else "Mono"}
    ModeAffEnum=Efficf_PIn
    UnitAffEnum=kW
    IDCMax={dc_limit:.12g}
    INomAC={ac_current:.12g}
{limits}
{profile}
  End of TConverter
{inputs}
  MasterSlave=No_M_S
  Night_Loss={night_loss_w}
End of PVObject pvGInverter
"""


class _BatteryChemistry(NamedTuple):
    technology: str
    cells: int
    nominal: float
    half_soc: float
    alpha: float
    charge: float
    discharge: float
    efficiency: float
    cycles: int
    years: float
    drop_mv: float


_BATTERIES = {
    "LFP": _BatteryChemistry("Li_LFP", 16, 3.20, 3.30, 0.16, 3.60, 2.80, 0.985, 6000, 15, 16),
    "NMC": _BatteryChemistry("Li_NMC", 14, 3.65, 3.70, 0.70, 4.15, 3.00, 0.980, 3500, 12, 18),
    "NCA": _BatteryChemistry("Li_NCA", 14, 3.60, 3.70, 0.70, 4.20, 3.00, 0.980, 3000, 12, 18),
    "LTO": _BatteryChemistry("Li_LTO", 22, 2.30, 2.35, 0.30, 2.80, 1.50, 0.990, 15000, 20, 12),
    "LeadAcid": _BatteryChemistry("Pb_Sealed_AGM", 24, 2.00, 2.06, 0.20, 2.40, 1.80, 0.900, 800, 10, 20),
}


def _battery_layout(chem, cells, voltage):
    """Factor the total series count into identical PVsyst BatteryModule blocks."""
    if voltage is not None:
        _positive(nominal_voltage_v=voltage)
    if cells is not None:
        if type(cells) is not int or not 2 <= cells <= 500:
            raise ValueError("n_cells_s must be an integer in 2..500")
        candidates = (cells,)
    elif voltage is None:
        candidates = (chem.cells,)
    else:
        # With voltage alone, allow a nearby factorable count within 2% of the chemistry estimate.
        ideal = voltage / chem.nominal
        candidates = sorted((n for n in range(2, 501) if abs(n - ideal) <= max(0.5, ideal * 0.02)),
                            key=lambda n: abs(n - ideal))
    for total in candidates:
        cell_v = chem.nominal if voltage is None else voltage / total
        if not chem.discharge < cell_v < chem.charge:
            continue
        limit = min(25, total, floor(80 / cell_v), floor(92 / chem.charge))
        for size in range(limit, 1, -1):
            if total % size == 0:
                return size, total // size, cell_v
    raise ValueError("BatteryModule requires a series divisor of 2..25 cells within 80 V nominal and 92 V charged")


def _battery_ratings(chem, voltage, parallel, capacity, energy, resistance, efficiency, charge, discharge):
    if type(parallel) is not int or not 1 <= parallel <= 200:
        raise ValueError("n_cells_p must be an integer in 1..200")
    if energy is not None:
        _positive(energy_kwh=energy)
        if capacity is None:
            capacity = energy * 1000 / voltage
    if capacity is None:
        raise ValueError("supply capacity_ah or energy_kwh")
    _positive(capacity_ah=capacity)
    _positive(nominal_energy_kwh=voltage * capacity / 1000)
    if energy is not None and abs(voltage * capacity / 1000 - energy) > 0.01 * energy:
        raise ValueError("capacity_ah and energy_kwh must agree within 1 percent at nominal voltage")
    i10 = capacity / parallel / 10
    if resistance is None:
        ohms = chem.drop_mv / 1000 / max(0.1, i10)
        ohms = round(ohms, 5) or ohms
    else:
        _positive(internal_resistance_mohm=resistance)
        if resistance * i10 > 40:
            raise ValueError("internal_resistance_mohm exceeds a 40 mV drop per cell at I10")
        ohms = resistance / 1000
    bounds = (float_info.min, 1) if chem.technology == "Pb_Sealed_AGM" else (0.88, 0.99)
    efficiency = chem.efficiency if efficiency is None else _bounded("coulombic_efficiency", efficiency, *bounds)
    charge = 0.5 * capacity if charge is None else charge
    discharge = capacity if discharge is None else discharge
    _positive(max_charge_current_a=charge, max_discharge_current_a=discharge, internal_resistance_ohm=ohms)
    return capacity, ohms, efficiency, charge, discharge


def _battery_profiles(cycles):
    if type(cycles) is not int or not 500 <= cycles <= 30000:
        raise ValueError("cycle_life_80dod must be an integer in 500..30000")
    rates = [(0.5, 0.94), (1, 0.97), (2, 0.99), (5, 1), (10, 1), (20, 1.01), (100, 1.02)]
    temperatures = [(-10, 0.72), (0, 0.85), (10, 0.95), (20, 1), (25, 1), (45, 1.01)]
    life = [(depth, round(cycles * ratio)) for depth, ratio in
            ((10, 4.5), (20, 2.8), (50, 1.5), (80, 1), (90, 0.82), (100, 0.65))]
    return "\n".join(_cubic_profile(tag, points, "  ") for tag, points in
                     (("CapaCourant", rates), ("CapaTemper", temperatures), ("NbCycleMax", life)))


def _battery_value(value, places):
    """Keep PVsyst's usual decimal places unless they would change the rating."""
    text = f"{value:.{places}f}"
    return text if float(text) == value else str(value)


def build_btr_text(model: str, manufacturer: str, chemistry: str = "LFP", *,
                   nominal_voltage_v: float | None = None, capacity_ah: float | None = None,
                   energy_kwh: float | None = None, n_cells_s: int | None = None, n_cells_p: int = 1,
                   internal_resistance_mohm: float | None = None, coulombic_efficiency: float | None = None,
                   max_charge_current_a: float | None = None, max_discharge_current_a: float | None = None,
                   soc_min: float = 0.10, soc_max: float = 0.95, cycle_life_80dod: int | None = None,
                   soh_eol: float = 0.80, lifetime_years_20c: float | None = None,
                   width_m: float = 0.60, height_m: float = 0.25, depth_m: float = 0.55,
                   weight_kg: float = 85.0) -> str:
    """Build a BatteryModule. Capacity is for the pack and resistance is per cell."""
    if type(chemistry) is not str or chemistry not in _BATTERIES:
        raise ValueError("chemistry must be LFP, NMC, NCA, LTO or LeadAcid")
    chem = _BATTERIES[chemistry]
    cells, blocks, cell_v = _battery_layout(chem, n_cells_s, nominal_voltage_v)
    capacity, ohms, efficiency, charge, discharge = _battery_ratings(
        chem, cell_v * (cells * blocks), n_cells_p, capacity_ah, energy_kwh, internal_resistance_mohm,
        coulombic_efficiency, max_charge_current_a, max_discharge_current_a)
    life = chem.years if lifetime_years_20c is None else lifetime_years_20c
    _positive(lifetime_years_20c=life, width_m=width_m, height_m=height_m, depth_m=depth_m, weight_kg=weight_kg)
    _bounded("soh_eol", soh_eol, 0.5, 0.95)
    _bounded("soc_min", soc_min, 0, 1)
    _bounded("soc_max", soc_max, 0, 1)
    if round(soc_min, 2) >= round(soc_max, 2):
        raise ValueError("soc_min must be below soc_max at 0.01 resolution")
    profiles = _battery_profiles(chem.cycles if cycle_life_80dod is None else cycle_life_80dod)
    header = _header("pvBattery", "$0000", model, manufacturer, f"estimated {chemistry} battery parameters")
    return header + f"""    Width={width_m:.3f}
    Height={height_m:.3f}
    Depth={depth_m:.3f}
    Weight={weight_kg:.2f}
  End of PVObject pvCommercial
  BattModeAff=PackBatt
  BattTechnol={chem.technology}
  Category=BatteryModule
  NCellSerie={cells}
  NCellParall={n_cells_p}
  NBlockSerie={blocks}
  NBlockParall=1
  CapNomC10={_battery_value(capacity, 2)}
  DataSheetCap={_battery_value(capacity, 2)}
  DataShDishHours=10.0
  PeukertCoeff={1.15 if chemistry == "LeadAcid" else 1.02:.2f}
  VNomCell={_battery_value(cell_v, 3)}
  VHalfSOC_TRef={chem.half_soc:.3f}
  AlphaSOC={chem.alpha:.3f}
  BattTempRef=25.0
  BattCoeffTemp=-0.0005
  ResInterne={_battery_value(ohms, 5)}
  EfficI={efficiency:.4f}
  SOCLD={soc_min:.2f}
  DVDech=0.15
  SOCLG={soc_max:.2f}
  VMax_Charge={chem.charge:.3f}
  VMinDischarge={chem.discharge:.3f}
  IMaxCharge={_battery_value(charge, 2)}
  IMaxDischarge={_battery_value(discharge, 2)}
  TempMinCharge=0.0
  TempMinDisch=-10.0
  ActivE_ResInt=0.000
  IAutoDech=0.001
  DureeVie20={_battery_value(life, 1)}
  SOHEOL={soh_eol:.2f}
{profiles}
End of PVObject pvBattery
"""


_ALIASES = {
    "PAN": {"cells_series": "cells_in_series", "thickness_m": "depth_m"},
    "OND": {},
    "BTR": {},
}


def _normalize_ond_total(plate):
    total = plate.pop("imax_total_a")
    mppt = plate.get("mppt_count", 1)
    if type(mppt) is not int or mppt < 1:
        raise ValueError("mppt_count must be a positive integer")
    _positive(imax_total_a=total)
    secondary = plate.get("imax_mppt_secondary_a")
    if secondary is not None:
        if mppt != 2:
            raise ValueError("secondary MPPT ratings require mppt_count == 2")
        _positive(imax_mppt_secondary_a=secondary)
        main = plate.setdefault("imax_mppt_a", total - secondary)
        _positive(imax_mppt_a=main)
        if not isclose(total, main + secondary, rel_tol=1e-6, abs_tol=1e-6):
            raise ValueError("conflicting OND nameplate fields: imax_total_a must equal the sum of MPPT currents")
    else:
        main = plate.setdefault("imax_mppt_a", total / mppt)
        _positive(imax_mppt_a=main)
        if not isclose(main, total / mppt, rel_tol=1e-6, abs_tol=1e-6):
            raise ValueError("conflicting OND nameplate fields: imax_total_a and imax_mppt_a")


def normalize_nameplate(kind: str, nameplate: dict[str, object]) -> dict[str, object]:
    """Map inspect-aligned aliases and reject unknown or missing fields before builder dispatch."""
    if not isinstance(nameplate, dict):
        raise ValueError("expected PAN, OND or BTR nameplate object")
    if kind == "PAN":
        builder = build_pan_text
    elif kind == "OND":
        builder = build_ond_text
    elif kind == "BTR":
        builder = build_btr_text
    else:
        raise ValueError("expected PAN, OND or BTR nameplate object")
    normalized = {}
    aliases = _ALIASES[kind]
    for key, value in nameplate.items():
        target = aliases.get(key, key)
        if target in normalized and normalized[target] != value:
            raise ValueError(f"conflicting {kind} nameplate fields: {key} and {target}")
        normalized[target] = value
    if kind == "OND" and "imax_total_a" in normalized:
        _normalize_ond_total(normalized)
    sig = inspect.signature(builder)
    allowed = set(sig.parameters)
    unknown = sorted(set(normalized) - allowed)
    if unknown:
        raise ValueError(f"unknown {kind} nameplate field(s): {', '.join(unknown)}; expected subset of {', '.join(sorted(allowed))}")
    missing = [name for name, param in sig.parameters.items()
               if param.default is inspect.Parameter.empty and name not in normalized]
    if missing:
        raise ValueError(f"missing required {kind} nameplate field(s): {', '.join(missing)}")
    return normalized
