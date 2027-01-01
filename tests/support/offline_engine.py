"""Deterministic transport for public service and replay tests without licensed software."""

from datetime import datetime, timezone

from pvsyst_auto import domain
from pvsyst_auto.native.engine import WindowsEngine


class OfflineEngine(WindowsEngine):
    def __init__(self, root):
        self.workspace = root / "work"
        self.profile = root / "profile" / "PVsystCLI.ini"
        self.transport = self
        self.runtime = domain.Runtime("a" * 64, 1)
        self.starts = []
        self.pdf_specs = []
        self.conversions = 0
        self.offset = 0
        self.grid = 8
        self.omit_loss = False
        self.import_kwh = None

    def convert(self, station, weather):
        self.conversions += 1
        site = (f"Site={station.site}\nTimeZone={station.offset / 60:g}\nLatitude={station.latitude}\n"
                f"Longitude={station.longitude}\nAltitude={station.altitude}\nEnd of PVObject pvSite\n").encode()
        self.weather = weather
        self.offset = station.offset
        start, end = (datetime.fromtimestamp(t + self.offset * 60, timezone.utc)
                      for t in (weather.timestamps_utc[0], weather.timestamps_utc[-1]))
        met = (f"PVObject_=pvMeteo\nNomF=Station.MET\nSiteM={station.site}\nTimeShiftTotalMin=0\nPasAccum=60\n"
               f"DateDebF={start:%d/%m/%y %H:%M}\nDateFinF={end:%d/%m/%y %H:%M}\nPVObject_SiteMet=pvSite\n")
        return met.encode() + site + b"End of PVObject pvMeteo\n", b"PVObject_=pvSite\n" + site

    def validate(self, runtime):
        domain.require(runtime == self.runtime, "unexpected test runtime")

    def dispatch(self, simulation, resumed):
        resumed()
        self.starts.append(simulation.workspace)
        output = simulation.plan.output
        site = self.files.inspect_site(simulation.path("SIT").read_bytes())
        self.offset = site["utc_offset_minutes"]
        names = list(output.required_variables)
        if self.omit_loss:
            names.remove("IL_Imax")
        units = dict(GlobInc="W/m2", GlobShd="W/m2", GlobSlg="W/m2", GlobBak="W/m2",
                     GlobHrz="W/m2", WindVel="m/s", PhiAng="deg", PlTilt="deg", SOC_End="frac")
        rows = ["date;" + ";".join(names), ";" + ";".join(units.get(name, "kWh") for name in names)]
        for i in range(output.interval_count):
            epoch = output.start_utc + i * output.cadence_seconds + self.offset * 60
            stamp = datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M")
            grid = -self.import_kwh if i == 0 and self.import_kwh is not None else self.grid
            values = dict(E_Grid=grid, EOutInv=8.4, EArray=10, IL_Imax=0, IL_Pmax=0, EGrdLim=0,
                          EACOhmL=0.2, EMVTrfL=0.1, EHVTrfL=0.05, EMVOhmL=0.03, EHVOhmL=0.02,
                          ShdElec=0.1, GlobInc=500, GlobShd=450, GlobSlg=490, SlgLoss=10,
                          GlobBak=50, GlobHrz=0, PhiAng=0, PlTilt=20, E_User=0.4, EFrGrid=0, E_Miss=0,
                          EDirUse=max(0.4, grid + 0.4),
                          EBatCh=0, EBatDis=0, SOC_End=0.5, CL_Chrg=0, CL_InvB=0)
            if output.mapped_wind:
                values["WindVel"] = self.weather.wind_m_s[i]
            rows.append(stamp + ";" + ";".join(str(values[key]) for key in names))
        simulation.result.write_bytes(("\n".join(rows) + "\n").encode())
        if simulation.pdf is not None:
            self.pdf_specs.append(simulation.pdf)
            spec = f"{simulation.pdf.language} {','.join(simulation.pdf.pages)}"
            simulation.pdf_report.write_bytes(f"%PDF-1.4\n% {spec}\n%%EOF\n".encode())
