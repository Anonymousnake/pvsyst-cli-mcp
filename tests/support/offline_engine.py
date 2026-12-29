"""Deterministic transport for public service and replay tests without licensed software."""

from pvsyst_auto import domain
from pvsyst_auto.native.engine import WindowsEngine


class OfflineEngine(WindowsEngine):
    def __init__(self, root):
        self.workspace = root / "work"
        self.profile = root / "profile" / "PVsystCLI.ini"
        self.transport = self
        self.runtime = domain.Runtime("a" * 64, 1)
        self.starts = []
        self.conversions = 0
        self.grid = 8
        self.omit_loss = False
        self.import_kwh = None

    def convert(self, station, weather):
        self.conversions += 1
        site = f"Site={station.site}\nTimeZone=-7\nEnd of PVObject pvSite\n".encode()
        met = (b"PVObject_=pvMeteo\nNomF=Station.MET\nSiteM=Mesa\nTimeShiftTotalMin=0\nPasAccum=60\n"
               b"DateDebF=01/01/25 00:00\nDateFinF=31/12/25 23:00\nPVObject_SiteMet=pvSite\n"
               + site + b"End of PVObject pvMeteo\n")
        self.weather = weather
        return met.replace(b"SiteM=Mesa", f"SiteM={station.site}".encode()), b"PVObject_=pvSite\n" + site

    def validate(self, runtime, *evidence):
        if evidence:
            self.weather = evidence[2]
            return super().validate(runtime, *evidence)
        domain.require(runtime == self.runtime, "unexpected test runtime")

    def dispatch(self, simulation, resumed):
        resumed()
        self.starts.append(simulation.workspace)
        rows = ["date;E_Grid;EOutInv;EArray;IL_Imax;IL_Pmax;GlobInc;WindVel", ";kWh;kWh;kWh;kWh;kWh;W/m2;m/s"]
        if self.omit_loss:
            rows[0] = rows[0].replace("IL_Imax", "EGrdLim")
        for index, line in enumerate(self.weather.wind_m_s):
            stamp = self.stamps[index]
            grid = -self.import_kwh if index == 0 and self.import_kwh is not None else self.grid
            rows.append(f"{stamp};{grid};9;10;0;0;500;{line}")
        simulation.result.write_bytes(("\n".join(rows) + "\n").encode())
