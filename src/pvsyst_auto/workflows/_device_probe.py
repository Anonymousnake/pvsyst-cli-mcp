"""A reproducible, isolated front-side experiment for an exact PAN/OND pair."""
from __future__ import annotations

import datetime as dt
import hashlib
import math
from pathlib import Path
from tempfile import TemporaryDirectory

from pvsyst_auto.components.store import ComponentStore
from pvsyst_auto.native.cli import PVsystCLI, build_sfi
from pvsyst_auto.project.paths import create_isolated_workspace
from pvsyst_auto.project.synthesize import synthesize_project_and_variant
from pvsyst_auto.project.variants import VariantStore
from pvsyst_auto.results import RegularResultCsv, verify_native_csv_context
from pvsyst_auto.weather.preparation import prepare_weather

_START = dt.datetime(2023, 6, 1)
_GHI = (200, 500, 800, 1000, 1075)
_TAMB = (0, 15, 25, 35)
_POWER = 'EArrNom EArrRef EArrMPP EArray EOutInv InvLoss IL_Pmax IL_Vmin IL_Vmax IL_Imax IL_Oper'.split()
_UNITS = {'GlobHor':'W/m²', 'GlobInc':'W/m²', 'GlobEff':'W/m²', 'T_Amb':'°C', 'TArray':'°C', 'UArray':'V', 'IArray':'A'}
_CONTEXT = {'Project':'Bench.PRJ', 'Simulation variant':'Bench.VC0', 'Geographical Site':'Bench.SIT', 'Weather data':'Bench.MET'}


def _weather():
    lines = ['#Weather data hourly data', '#Site;Bench', '#Country;US', '#Data Source;Controlled reference conditions',
             '#Time step;Hour', '#Year;2023', '#Latitude;32.0', '#Longitude;-105.0', '#Altitude;300', '#Time Zone;-7',
             'Year;Month;Day;Hour;GHI;DHI;Tamb', ';;;;W/m2;W/m2;deg.C']
    for i in range(8760):
        t = dt.datetime(2023, 1, 1) + dt.timedelta(hours=i)
        noon = 725 - 185*math.cos(2*math.pi*(i//24+10)/365)
        g, temp = round(noon*max(0, math.cos((t.hour-11.5)*math.pi/12))**1.4), 20
        if t.month == 6 and t.day <= 20 and t.hour in (11, 12):
            g, temp = _GHI[(t.day-1)%5], _TAMB[(t.day-1)//5]
        lines.append(f'2023;{t.month};{t.day};{t.hour};{g};{g//5};{temp}')
    return ('\n'.join(lines)+'\n').encode('ascii')


def run_probe(cli, selected, files, circuit):
    with TemporaryDirectory(prefix='pvqual-') as temp:
        ws = create_isolated_workspace(Path(temp))
        native = PVsystCLI(cli.cli, ws, timeout=cli.timeout, max_transient_retries=cli.max_transient_retries)
        store = VariantStore(ws, ComponentStore(ws))
        for kind, raw in files.items():
            store.components._new(kind, selected[kind]['name'], raw)
        (ws/'Meteo/Bench.csv').write_bytes(_weather())
        weather = prepare_weather(native, csv_name='Bench.csv', year=2023, sit_name='Bench.SIT', met_name='Bench.MET',
                                  country_code='US', time_basis='local_standard_interval_start', dry_run=False,
                                  allow_window_creation=True)
        if weather['stage'] != 'prepared' or weather.get('issues'):
            raise ValueError(f"Controlled weather preparation failed: {weather.get('issues')}")
        row = dict(subarray_id=1, orientation_id=1, pan_name=selected['PAN']['name'], ond_name=selected['OND']['name'],
                   n_mod_serie=circuit['series_modules'], n_string_ch=circuit['strings'], n_inverter=1,
                   n_inv_mppt=circuit['ports'], independent_mppt=True,
                   pnom_ac_in_mppt=circuit['inverter_kw']/circuit['ports'], dc_wiring_loss_pct=0,
                   pmism_mpp=0, module_quality_loss=0, lid_loss=0)
        q = synthesize_project_and_variant(store, site_name='Bench.SIT', met_name='Bench.MET', subarrays=[row],
                                           tilt_deg=0, azimuth_deg=0, u_factor=29)
        store.create_project('Bench.PRJ', q['prj_text'], {'VC0':q['vc0_text']})
        sfi, result = ws/'Models/Bench.SFI', ws/'Results/Bench.csv'
        build_sfi(sfi, ['vi'+s for s in (*_UNITS, *_POWER)])
        native.run_simulation('Bench.PRJ', 'VC0', sfi=sfi, out_csv=result, met=ws/'Meteo/Bench.MET',
                              site=ws/'Sites/Bench.SIT', time_step='hour', start_date='2023.06.01',
                              end_date='2023.06.20', allow_window_creation=True, log_level=3)
        for kind, raw in files.items():
            if store.components._path(kind, selected[kind]['name']).read_bytes() != raw:
                raise ValueError('Native probe device changed during simulation')
        return result.read_bytes()


def _rows(path):
    verify_native_csv_context(path, _CONTEXT)
    reader = RegularResultCsv(path)
    for i, (stamp, row, interval) in enumerate(reader.iter_rows()):
        if not i and any(reader.units.get(k) != unit for k, unit in _UNITS.items()):
            raise ValueError(f'Unexpected diagnostic units: {reader.units}')
        if stamp != _START+dt.timedelta(hours=i) or interval != 1 or i >= 480:
            raise ValueError('Unexpected probe simulation period')
        values = {k:row[reader.idx[k]] for k in _UNITS}
        values.update({k:reader.cell_kwh_opt(row, k, interval) for k in _POWER})
        if any(v is None or not math.isfinite(v) for v in values.values()):
            raise ValueError('Probe requires complete, finite native channels')
        if stamp.hour in (11, 12) and (abs(values['GlobHor']-_GHI[(stamp.day-1)%5]) > 1 or
                                      abs(values['T_Amb']-_TAMB[(stamp.day-1)//5]) > .1):
            raise ValueError('Controlled conditions missing from native weather')
        yield stamp, values
    if reader.rows_count != 480:
        raise ValueError('Probe needs 480 consecutive native hours')


def evaluate_probe(raw, circuit, pan, ond_specs, tolerance):
    with TemporaryDirectory(prefix='pvread-') as folder:
        path = Path(folder)/'Bench.csv'
        path.write_bytes(raw)
        rows = list(_rows(path))
    points, active, issues = [], [], []
    for stamp, v in rows:
        if v['EArray'] > circuit['inverter_kw']*.01 and v['EOutInv'] > 0:
            active.append(v)
        if stamp.hour == 12:
            if v['GlobEff'] <= 0 or v['EArrMPP'] <= 0:
                raise ValueError('Controlled point lacks useful irradiation or module MPP')
            points.append(dict(ghi_wm2=v['GlobHor'], effective_wm2=v['GlobEff'], ambient_c=v['T_Amb'], cell_c=v['TArray'],
                               mpp_w=round(1000*v['EArrMPP']/circuit['modules'], 6),
                               operating_v=v['UArray'], operating_a=v['IArray'], ac_kw=v['EOutInv']))
    if not active:
        raise ValueError('No native DC/AC operating samples')
    nominal = sum(v['EArrNom'] for _, v in rows)*1e6 / (sum(v['GlobEff'] for _, v in rows)*circuit['modules'])
    reference = sum(v['EArrRef'] for _, v in rows)*1e6 / (sum(v['GlobInc'] for _, v in rows)*circuit['modules'])
    if abs(100*(nominal/pan['PNom']-1)) > tolerance:
        issues.append('native_nominal_mismatch')
    if abs(100*(reference/pan['PNom']-1)) > tolerance:
        issues.append('native_reference_mismatch')
    if nominal >= pan['Voc']*pan['ISC']:
        issues.append('native_nominal_exceeds_voc_isc')
    if any(a['mpp_w'] >= b['mpp_w'] for j in range(0,20,5) for a,b in zip(points[j:j+4],points[j+1:j+5])):
        issues.append('native_irradiance_response')
    if any(a['cell_c'] >= b['cell_c'] or a['mpp_w'] <= b['mpp_w'] for a,b in zip(points,points[5:])):
        issues.append('native_temperature_response')
    iv_error = max(abs(100*(v['UArray']*v['IArray']/1000/v['EArray']-1)) for v in active)
    if iv_error > .25:
        issues.append('native_iv_closure')
    peak = max(100*v['EOutInv']/v['EArray'] for v in active)
    if peak > 100.02 or (ond_specs.get('effic_max_pct') and peak > ond_specs['effic_max_pct']+.25):
        issues.append('native_conversion_efficiency')
    if max(v['UArray'] for v in active) > circuit['absolute_limit_v']*1.001:
        issues.append('native_absolute_voltage_limit')
    limit = circuit.get('dc_current_limit_a')
    if limit and max(v['IArray'] for v in active) > limit*1.005:
        issues.append('native_current_limit')
    buckets = []
    for lo,hi in ((0, .25), (.25,.75), (.75,math.inf)):
        group = [v for v in active if lo <= v['EArray']/circuit['inverter_kw'] < hi]
        if group:
            buckets.append(dict(min_load_pct=lo*100, hours=len(group),
                                efficiency_pct=round(100*sum(v['EOutInv'] for v in group)/sum(v['EArray'] for v in group),5)))
    if len(buckets) < 2:
        issues.append('insufficient_efficiency_range')
    losses = {k:dict(hours=sum(v[k]>0 for _,v in rows), kwh=round(sum(v[k] for _,v in rows),6))
              for k in _POWER if k.startswith('IL_')}
    return dict(hours=len(rows), controls=points, operating_hours=len(active), native_nominal_w=round(nominal,6),
                native_reference_w=round(reference,6), nominal_delta_pct=round(100*(nominal/pan['PNom']-1),6),
                max_dc_vi_error_pct=round(iv_error,6), peak_efficiency_pct=round(peak,5), efficiency=buckets,
                max_dc_current_a=max(v['IArray'] for v in active), losses=losses,
                limits_unobserved=[k for k,v in losses.items() if not v['hours'] and k!='IL_Oper'],
                csv_sha256=hashlib.sha256(raw).hexdigest(), issues=issues)
