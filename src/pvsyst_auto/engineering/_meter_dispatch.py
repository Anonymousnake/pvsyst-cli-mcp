"""AC meter counterfactuals with identical load, PV output and usable battery limits."""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from pvsyst_auto.results import RegularResultCsv
from pvsyst_auto.validation import finite_number


ZERO = Decimal(0)


def _positive(raw, key, *, default=None, maximum=1e12, zero=False):
    n = finite_number(raw.get(key, default), 'dispatch.' + key, minimum=0, maximum=maximum)
    if n == 0 and not zero:
        raise ValueError(f'dispatch.{key} must be positive')
    return Decimal(str(n))


class MeterDispatch:
    """Track two independent AC-coupled schedules. Stored energy above the SOC floor starts at zero."""

    def __init__(self, spec, step, pv_file=None):
        self.dt = Decimal(step) / 60
        self.power_kw = _positive(spec, 'power_kw')
        self.capacity = _positive(spec, 'usable_kwh')
        self.eta = _positive(spec, 'round_trip_efficiency', default=0.9, maximum=1).sqrt()
        self.limit = _positive(spec, 'max_grid_import_kw', zero=True) if spec.get('max_grid_import_kw') is not None else None
        self.target = _positive(spec, 'discharge_target_kw', default=0, zero=True)
        self.charge, self.discharge = (spec.get(key) for key in ('grid_charge_hours', 'discharge_hours'))
        for hours in (self.charge, self.discharge):
            if (not isinstance(hours, list) or not hours or any(type(h) is not int or not 0 <= h <= 23 for h in hours)
                    or len(set(hours)) != len(hours)):
                raise ValueError('Dispatch schedules require distinct local hours in 0..23')
        if set(self.charge) & set(self.discharge):
            raise ValueError('Grid charge and discharge hours overlap')
        self.state = dict.fromkeys(('solar_charge', 'grid_enabled'), ZERO)
        self.pv = RegularResultCsv(pv_file) if pv_file else None
        self.pv_rows = self.pv.iter_rows() if self.pv else None

    def _pv_kw(self, stamp, row, number):
        if self.pv is None:
            return number(row.get('pv_kw'), 'pv_kw')
        if 'pv_kw' in row:
            raise ValueError('Use either a native PV CSV or an inline pv_kw column')
        record = next(self.pv_rows, None)
        if record is None or record[0] != stamp or abs(float(self.dt) - record[2]) > 1e-9:
            raise ValueError(f'PV and meter timestamps or steps differ at {stamp}')
        if self.pv.rows_count <= 2:
            if (self.pv.headers.count('E_Grid') != 1 or set(self.pv.idx) & {'E_User', 'EFrGrid', 'EBatCh', 'EBatDis'}):
                raise ValueError('Use a PV-only signed E_Grid CSV without site load or storage flows')
        value = self.pv.cell_kwh_opt(record[1], 'E_Grid', record[2])
        if value is None:
            raise ValueError(f'Invalid E_Grid at {stamp}')
        return number(value / record[2], 'E_Grid', signed=True)

    def step(self, stamp: datetime, row, number):
        if any(key in row for key in ('no_storage_kw', 'solar_charge_kw', 'grid_enabled_kw',
                                       'no_storage_export_kw', 'solar_charge_export_kw', 'grid_enabled_export_kw')):
            raise ValueError('Do not mix input scenario traces with generated dispatch')
        net = number(row['load_kw'], 'load_kw') - self._pv_kw(stamp, row, number)
        demand, surplus = max(net, ZERO), max(-net, ZERO)
        flows = {'no_storage': (demand, surplus, {})}
        for name, start in self.state.items():
            room = min(self.power_kw, (self.capacity - start) / (self.dt * self.eta))
            solar = min(room, surplus)
            grid = discharge = ZERO
            if name == 'grid_enabled' and stamp.hour in self.charge:
                grid = room - solar
                if self.limit is not None:
                    grid = min(grid, max(ZERO, self.limit - demand))
            elif stamp.hour in self.discharge and demand > 0:
                discharge = min(self.power_kw, max(ZERO, demand - self.target), start * self.eta / self.dt)
            end = start + (solar + grid) * self.dt * self.eta - discharge * self.dt / self.eta
            if not Decimal('-1e-8') <= end <= self.capacity + Decimal('1e-8'):
                raise ValueError('Storage balance outside the usable energy range')
            self.state[name] = max(ZERO, min(self.capacity, end))
            flows[name] = (demand + grid - discharge, surplus - solar, {
                'solar_to_battery_kwh': solar * self.dt, 'grid_to_battery_kwh': grid * self.dt,
                'battery_to_load_kwh': discharge * self.dt, 'opening_usable_kwh': start,
                'closing_usable_kwh': self.state[name]})
        return flows

    def finish(self):
        if self.pv_rows is not None and next(self.pv_rows, None) is not None:
            raise ValueError('PV data extends beyond the supplied meter periods')
