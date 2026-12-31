"""Read-only discovery of loose PVsyst files and nameplate-based component text."""

from collections.abc import Iterable, Iterator
from math import exp, expm1, isfinite, log, sqrt
import os
from pathlib import Path
import stat
from sys import float_info


__all__ = ("discover_pvsyst_roots", "search_catalog", "resolve_component_path", "build_pan_text", "build_ond_text")

_Roots = Iterable[str | Path] | None
_SUFFIXES = {
    "components": (".pan", ".ond"), "modules": (".pan",), "inverters": (".ond",),
    "sites": (".sit", ".met", ".csv"), "projects": (".prj",), "variants": (".vc?",),
}
_KINDS = {".pan": "module", ".ond": "inverter", ".prj": "project", ".vc?": "variant"}
_SKIP = {"__pycache__", "node_modules", "venv", "cache", "pvmoduledb.csv", "inverterdb.csv"}
_PAN_FIELDS = {"pnom": "rated_power_w", "voc": "voc_v", "isc": "isc_a", "vmp": "vmp_v", "imp": "imp_a"}
_OND_FIELDS = {
    "pnomconv": "rated_power_kw", "vmppmin": "vmin_mppt_v", "vmppmax": "vmax_mppt_v",
    "vabsmax": "vmax_abs_v", "nbmppt": "mppt_count",
}


def _read_text(path: Path, size: int) -> str:
    """Bound catalog I/O even when a file has the wrong extension."""
    try:
        with path.open("rb") as stream:
            data = stream.read(size)
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            return data.decode("utf-16")
        if b"\0" in data[:64]:
            return data.decode("utf-16-le")
        try:
            return data.decode("utf-8-sig")
        except UnicodeDecodeError:
            return data.decode("latin-1")
    except (OSError, UnicodeError):
        return ""


def _ini_roots(path: Path) -> Iterator[Path]:
    directory = False
    for line in _read_text(path, 1024 * 1024).splitlines():
        line = line.strip()
        if line.startswith("["):
            directory = line.casefold() == "[directory]"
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
    return (not name.startswith(".") and name.casefold() not in _SKIP
            and not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT and not stat.S_ISLNK(info.st_mode))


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
            # Windows DirEntry.stat() reports zero links even for a regular file.
            try:
                if path.lstat().st_nlink != 1:
                    continue
            except OSError:
                continue
            seen.add(path)
            yield path, _KINDS.get(suffix, "site"), root


def _assignments(text: str) -> Iterator[tuple[str, str, str]]:
    """Project direct ratings and identity only. Nested curves have their own fields."""
    stack = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("End of "):
            if stack:
                stack.pop()
            continue
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key, value = key.strip().casefold(), value.strip()
        if key.startswith("pvobject_") or value in ("TConverter", "TCubicProfile"):
            stack.append(key)
        elif not stack or stack == ["pvobject_"]:
            yield "", key, value
        elif len(stack) <= 2 and stack[:-1] in ([], ["pvobject_"]):
            if stack[-1] in ("pvobject_commercial", "converter"):
                yield stack[-1], key, value


def _rating(raw: str | None, key: str) -> float | int | None:
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    if not isfinite(value):
        return None
    if key == "nbmppt":
        return int(value) if value.is_integer() and value > 0 else None
    return value


def _summary(path: Path) -> dict:
    fields = {}
    for owner, key, raw in _assignments(_read_text(path, 65536)):
        if fields.setdefault((owner, key), raw) != raw:
            fields[owner, key] = None
    commercial = "pvobject_commercial"
    summary = {
        "model": fields.get((commercial, "model"), fields.get(("", "model"))),
        "manufacturer": (fields.get((commercial, "manufacturer")) or fields.get((commercial, "manufact"))
                         or fields.get(("", "manufacturer")) or fields.get(("", "manufact"))),
    }
    module = path.suffix.casefold() == ".pan"
    for key, target in (_PAN_FIELDS if module else _OND_FIELDS).items():
        raw = fields.get(("", key))
        if not module and key != "nbmppt":
            raw = fields.get(("converter", key), raw)
        summary[target] = _rating(raw, key)
    return summary


def _reference(path: Path, root: Path, workspace: Path) -> tuple[str, str]:
    if path.is_relative_to(workspace):
        return "workspace", path.relative_to(workspace).as_posix()
    builtin = any(part.casefold() == "dataro" for part in root.parts)
    return ("pvsyst_builtin" if builtin else "pvsyst_user"), str(path)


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
    for path, category, root in _files(roots, kind):
        if stem and path.stem.casefold() != stem:
            continue
        summary = _summary(path) if category in ("module", "inverter") else {}
        labels = (path.name, summary.get("model"), summary.get("manufacturer"))
        haystack = " ".join(filter(None, labels)).casefold()
        if not all(word in haystack for word in words):
            continue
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
        return stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    except (OSError, ValueError):
        return False


def _component_file(path: Path, roots: tuple[Path, ...], kind: str) -> Path:
    if path.suffix.casefold() not in _SUFFIXES[kind]:
        raise ValueError("component extension does not match the requested kind")
    if path.is_absolute():
        base = next((root for root in roots if path.is_relative_to(root)), Path(path.anchor))
        if _direct_file(path, base):
            return path
    elif len(path.parts) > 1:
        for root in roots:
            if _direct_file(root / path, root):
                return root / path
    else:
        for candidate, _, _ in _files(roots, kind):
            if candidate.name.casefold() == path.name.casefold():
                return candidate
    raise FileNotFoundError(str(path))


def resolve_component_path(workspace_root: str | Path, ref: str | Path, kind: str, *,
                           extra_roots: _Roots = None) -> Path:
    """Resolve an explicit file, then an exact filename or unique model without a result cap."""
    aliases = {"pan": "modules", "module": "modules", "ond": "inverters", "inverter": "inverters"}
    kind = aliases.get(kind.casefold(), kind.casefold())
    if kind not in ("modules", "inverters", "components"):
        raise ValueError("expected a module or inverter kind")
    text = str(ref).strip()
    path = Path(text)
    if not text or ".." in path.parts:
        raise ValueError("invalid component reference")
    roots = discover_pvsyst_roots(workspace_root, extra_roots=extra_roots)
    if path.is_absolute() or path.suffix.casefold() in _SUFFIXES["components"]:
        return _component_file(path, roots, kind)
    match = None
    for candidate, _, _ in _files(roots, kind):
        model = _summary(candidate)["model"]
        if model and model.casefold() == text.casefold():
            if match is not None:
                raise ValueError("ambiguous component model: supply the file path")
            match = candidate
    if match is None:
        raise FileNotFoundError(text)
    return match


# Thermal voltage per cell at 25 degC. The kernel uses a constant 1.12 eV silicon band gap.
_VT = 1.380649e-23 * 298.15 / 1.602176634e-19


def _positive(**ratings: float) -> None:
    for name, value in ratings.items():
        if type(value) not in (int, float) or not 0 < value <= float_info.max:
            raise ValueError(f"{name} must be a positive finite number")


def _header(root: str, flags: str, model: str, manufacturer: str, source: str) -> str:
    for label in (model, manufacturer):
        if (type(label) is not str or not label.strip() or label != label.strip()
                or not label.isprintable() or "\ufffd" in label or label in ("TConverter", "TCubicProfile")):
            raise ValueError("supply a printable single-line model and manufacturer")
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


def build_pan_text(model: str, manufacturer: str, pmax_w: float, voc_v: float, isc_a: float,
                   vmp_v: float, imp_a: float, length_m: float, width_m: float, *,
                   cells_in_series: int = 72, temp_coeff_voc_pct_per_c: float = -0.26,
                   temp_coeff_isc_pct_per_c: float = 0.045, temp_coeff_pmax_pct_per_c: float = -0.30,
                   vmax_iec_v: float = 1500.0, bifaciality: float = 0.0, cells_in_parallel: int = 1) -> str:
    """Generate a mono-silicon PAN. Resistances and temperature response are fitted estimates."""
    _positive(pmax_w=pmax_w, voc_v=voc_v, isc_a=isc_a, vmp_v=vmp_v, imp_a=imp_a,
              length_m=length_m, width_m=width_m, vmax_iec_v=vmax_iec_v, mu_isc=temp_coeff_isc_pct_per_c)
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
        gamma, series, shunt, mu_gamma = _diode(voc_v, isc_a, vmp_v, imp_a, cells_in_series,
                                               mu_isc, temp_coeff_pmax_pct_per_c)
    except ArithmeticError as error:
        raise ValueError("unrepresentable silicon diode parameters") from error
    _positive(series=series, shunt_zero=4 * shunt)
    flags = "$00800000" if bifaciality else "$00"
    header = _header("pvModule", flags, model, manufacturer, "estimated silicon diode parameters")
    return header + f"""    Width={width_m:.12g}
    Height={length_m:.12g}
    Depth=0.035
  End of PVObject pvCommercial
  Technol=mtSiMono
  NCelS={cells_in_series}
  NCelP={cells_in_parallel}
  NDiode=3
  SubModuleLayout={"slTwinHalfCells" if cells_in_parallel == 2 else "slInLength"}
  LargApp={width_m:.12g}
  LongApp={length_m:.12g}
  GRef=1000
  TRef=25.0
  PNom={pmax_w:.12g}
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
  mPmpp={temp_coeff_pmax_pct_per_c:.12g}
  RShunt={shunt:.12g}
  Rp_0={4 * shunt:.12g}
  Rp_Exp=5.5
  RSerie={series:.12g}
  Gamma={gamma:.12g}
  muGamma={mu_gamma:.12g}
End of PVObject pvModule
"""


def _efficiency_profile(nominal: float, maximum: float, efficiency: float) -> str:
    """Estimate a single-voltage Mode 1 input/output curve in watts from peak efficiency."""
    threshold = 0.00475 * nominal
    peak = efficiency / 100
    _positive(threshold=threshold, full_efficiency=peak * 0.995)
    _positive(maximum_input=maximum / (peak * 0.995))
    # Fraction of rated AC output, relative efficiency, European weighting.
    loads = ((0.03, 0.935, 0), (0.05, 0.965, 0.03), (0.10, 0.98, 0.06),
             (0.20, 0.993, 0.13), (0.30, 0.998, 0.10), (0.50, 1.0, 0.48))
    points = [(threshold, 0)]
    for load, ratio, _ in loads:
        watts = nominal * load
        points.append((watts / (peak * ratio), watts))
    points.append((maximum / (peak * 0.995), maximum))
    full_load = 1 - 0.005 * (0.5 * nominal) / (maximum - 0.5 * nominal)
    euro = efficiency * (sum(ratio * weight for _, ratio, weight in loads) + 0.20 * full_load)
    rows = "\n".join(f"      Point_{i}={pin:.12g},{pout:.12g}" for i, (pin, pout) in enumerate(points, 1))
    return f"""    PSeuil={threshold:.12g}
    EfficMax={efficiency:.12g}
    EfficEuro={euro:.12g}
    PInEffMax={0.5 * nominal / peak:.12g}
    PThreshEff={threshold:.12g}
    ProfilPIO=TCubicProfile
      NPtsMax=11
      NPtsEff=8
      Mode=1
{rows}
    End of TCubicProfile"""


def build_ond_text(model: str, manufacturer: str, pnom_kw: float, *, pmax_kw: float | None = None,
                   vmin_mppt_v: float, vmax_mppt_v: float, vmax_abs_v: float, imax_mppt_a: float,
                   isc_max_mppt_a: float | None = None, mppt_count: int = 1, terminals_per_mppt: int = 2,
                   vac_v: float = 400.0, efficiency_pct: float = 98.5, phases: int = 3) -> str:
    """Generate an MPPT OND with uniform ports and an estimated efficiency curve.

    Without a separate short-circuit limit, conservatively cap it at the operating limit.
    """
    maximum = pnom_kw if pmax_kw is None else pmax_kw
    short = imax_mppt_a if isc_max_mppt_a is None else isc_max_mppt_a
    _positive(pnom_kw=pnom_kw, pmax_kw=maximum, vmin_mppt_v=vmin_mppt_v, vmax_mppt_v=vmax_mppt_v,
              vmax_abs_v=vmax_abs_v, imax_mppt_a=imax_mppt_a, isc_max_mppt_a=short, vac_v=vac_v,
              efficiency_pct=efficiency_pct)
    if any(type(count) is not int or count < 1 for count in (mppt_count, terminals_per_mppt)):
        raise ValueError("MPPT and terminal counts must be positive integers")
    if type(phases) is not int or phases not in (1, 3):
        raise ValueError("specify one or three phases")
    if not vmin_mppt_v < vmax_mppt_v <= vmax_abs_v:
        raise ValueError("invalid MPPT voltage window")
    if maximum < pnom_kw or short < imax_mppt_a or efficiency_pct > 100:
        raise ValueError("invalid inverter power, current or efficiency")
    source = "estimated efficiency curve"
    if isc_max_mppt_a is None:
        source += ", short-circuit limit assumed equal to operating limit"
    header = _header("pvGInverter", "$0570", model, manufacturer, source)
    _positive(mppt_count=mppt_count, total_inputs=terminals_per_mppt * mppt_count)
    dc_limit = imax_mppt_a * mppt_count
    ac_current = pnom_kw * 1000 / (sqrt(phases) * vac_v)
    _positive(dc_limit=dc_limit, ac_current=ac_current)
    profile = _efficiency_profile(pnom_kw * 1000, maximum * 1000, efficiency_pct)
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
    TPNom=50.0
    TPMax=60.0
    TPLim1=60.0
{profile}
  End of TConverter
  NbInputs={terminals_per_mppt * mppt_count}
  NbMPPT={mppt_count}
  IMaxMain={imax_mppt_a:.12g}
  IscMax={short:.12g}
  MasterSlave=No_M_S
  Night_Loss=3.0
End of PVObject pvGInverter
"""
