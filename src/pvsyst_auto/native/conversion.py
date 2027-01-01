"""Licensed fixed-standard-time station import, separate from simulation starts."""

from decimal import Decimal
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ..domain import Runtime, WeatherSeries, require
from .cli import PVsystCLI
from .materialize import create_workspace, read_regular
from .variant import SITE_LABEL, lines, number, site_identifier, value
from .weather import conversion_inputs
from .windows import profile_queue, protect_profile, run_contained, verify_profile


def _convert(cli, runtime, root, arguments, target):
    def ready():
        cli.validate(runtime)
        verify_profile(cli.profile)

    require(not target.exists(), "weather target already exists")
    with protect_profile(cli.profile, root):
        run_contained([str(cli.executable), *arguments], root, cli.timeout, lambda: None, before_resume=ready)
    require(target.is_file(), "PVsystCLI did not produce " + target.suffix)
    return read_regular(target, within=root)


def _label_site(data, site):
    # Keep the CLI identifier in Site/SiteM and bind the survey name to it in
    # the native comment. Never decode or rewrite the MET samples.
    header, marker, body = data.partition(b"PVObject_SiteMet=pvSite")
    rows = header.splitlines(keepends=True)
    label = (SITE_LABEL + site.encode("utf-8").hex()).encode("ascii")
    for index, row in enumerate(rows):
        if row.partition(b"=")[0].strip() == b"Comment":
            text = row.rstrip(b"\r\n")
            rows[index] = text + b" " + label + row[len(text):]
            break
    else:
        newline = b"\r\n" if b"\r\n" in header else b"\n"
        rows.insert(1, b"Comment=" + label + newline)
    return b"".join(rows) + marker + body


def _validate_site(data, identifier, latitude, longitude, altitude, offset):
    rows = lines(data)
    require(value(rows, "Site") == identifier and number(rows, "TimeZone") * 60 == offset
            and abs(number(rows, "Latitude") - Decimal(str(latitude))) <= Decimal("0.01")
            and abs(number(rows, "Longitude") - Decimal(str(longitude))) <= Decimal("0.01")
            and abs(number(rows, "Altitude") - Decimal(str(altitude))) <= 2, "converted site differs from input")


def convert_station(cli: PVsystCLI, runtime: Runtime, series: WeatherSeries, *, site: str, latitude: float,
                    longitude: float, altitude: float, country: str, offset: int) -> tuple[bytes, bytes]:
    identifier = site_identifier(site)
    require(re.fullmatch("[A-Z]{2}", country) and -90 <= latitude <= 90 and -180 <= longitude <= 180
            and -500 <= altitude <= 9000, "invalid station coordinates or country")
    inputs = conversion_inputs(series, utc_offset_minutes=offset)
    cli.validate(runtime)
    with TemporaryDirectory() as temporary, profile_queue(cli.profile, 60):
        root = Path(temporary) / "PVsyst8.1_Data"
        create_workspace(root)
        monthly, station, format_file = (root / "UserData" / name for name in ("Site.csv", "Station.csv", "Wind.MEF"))
        monthly.write_bytes(inputs.monthly_csv)
        station.write_bytes(inputs.import_csv)
        format_file.write_bytes(inputs.mef)
        sit = root / "Sites" / "Station.SIT"
        met = root / "Meteo" / "Station.MET"
        create = ["create-site", f"-sn:{identifier}", f"-lat:{latitude}", f"-lon:{longitude}", f"-wdf:{monthly}",
                  f"-osf:{sit}", f"-alt:{altitude}", f"-tz:{offset / 60}"]
        if country != "XX":
            create.append(f"-cc:{country}")
        site_bytes = _convert(cli, runtime, root, create, sit)
        _validate_site(site_bytes, identifier, latitude, longitude, altitude, offset)
        convert = ["convert-meteo", f"-icf:{station}", f"-imf:{format_file}", f"-isf:{sit}", f"-omf:{met}", "-imt:0"]
        met_bytes = _convert(cli, runtime, root, convert, met)
        require(b"End of PVObject pvMeteo" in met_bytes and read_regular(sit, within=root) == site_bytes,
                "invalid conversion")
        if identifier != site:
            return _label_site(met_bytes, site), _label_site(site_bytes, site)
        return met_bytes, site_bytes
