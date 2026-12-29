"""Licensed fixed-standard-time station import, separate from simulation starts."""

from pathlib import Path
import re
from tempfile import TemporaryDirectory

from ..domain import Runtime, WeatherSeries, require
from .cli import PVsystCLI
from .materialize import create_workspace, read_regular
from .variant import lines, number, value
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
    return read_regular(target)


def convert_station(cli: PVsystCLI, runtime: Runtime, series: WeatherSeries, *, site: str, latitude: float,
                    longitude: float, altitude: float, country: str, offset: int) -> tuple[bytes, bytes]:
    require(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9 _-]{0,60}", site), "invalid site identifier")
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
        create = ["create-site", f"-sn:{site}", f"-lat:{latitude}", f"-lon:{longitude}", f"-wdf:{monthly}",
                  f"-osf:{sit}", f"-alt:{altitude}", f"-tz:{offset / 60}", f"-cc:{country}"]
        site_bytes = _convert(cli, runtime, root, create, sit)
        rows = lines(site_bytes)
        require(value(rows, "Site") == site and number(rows, "TimeZone") * 60 == offset
                and float(number(rows, "Latitude")) == latitude and float(number(rows, "Longitude")) == longitude
                and float(number(rows, "Altitude")) == altitude, "converted site differs from input")
        convert = ["convert-meteo", f"-icf:{station}", f"-imf:{format_file}", f"-isf:{sit}", f"-omf:{met}", "-imt:0"]
        met_bytes = _convert(cli, runtime, root, convert, met)
        require(b"End of PVObject pvMeteo" in met_bytes and read_regular(sit) == site_bytes, "invalid conversion")
        return met_bytes, site_bytes
