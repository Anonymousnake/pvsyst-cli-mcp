use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;
use rayon::prelude::*;

/// Extract `Vec<f64>` from raw native-endian `bytes` (e.g. `array('d').tobytes()`) or a Python sequence.
fn extract_f64_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<f64>> {
    if let Ok(b) = obj.downcast::<PyBytes>() {
        let raw = b.as_bytes();
        if raw.len() % 8 != 0 {
            return Err(PyValueError::new_err("f64 byte buffer length must be a multiple of 8"));
        }
        return Ok(raw
            .chunks_exact(8)
            .map(|c| f64::from_ne_bytes([c[0], c[1], c[2], c[3], c[4], c[5], c[6], c[7]]))
            .collect());
    }
    obj.extract::<Vec<f64>>()
}

/// Extract `Vec<u8>` from raw `bytes` (e.g. `array('B').tobytes()`) or a checked Python integer sequence.
fn extract_u8_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<u8>> {
    if let Ok(b) = obj.downcast::<PyBytes>() {
        return Ok(b.as_bytes().to_vec());
    }
    if let Ok(raw) = obj.extract::<&[u8]>() {
        return Ok(raw.to_vec());
    }
    let ints: Vec<i64> = obj.extract()?;
    let mut out = Vec::with_capacity(ints.len());
    for v in ints {
        out.push(u8::try_from(v).map_err(|_| PyValueError::new_err(format!("Integer {v} out of u8 range 0..=255")))?);
    }
    Ok(out)
}

/// Extract `Vec<u32>` from raw native-endian `bytes` (e.g. `array('I').tobytes()`) or a checked Python integer sequence.
fn extract_u32_vec(obj: &Bound<'_, PyAny>) -> PyResult<Vec<u32>> {
    if let Ok(b) = obj.downcast::<PyBytes>() {
        let raw = b.as_bytes();
        if raw.len() % 4 != 0 {
            return Err(PyValueError::new_err("u32 byte buffer length must be a multiple of 4"));
        }
        return Ok(raw
            .chunks_exact(4)
            .map(|c| u32::from_ne_bytes([c[0], c[1], c[2], c[3]]))
            .collect());
    }
    let ints: Vec<i64> = obj.extract()?;
    let mut out = Vec::with_capacity(ints.len());
    for v in ints {
        out.push(u32::try_from(v).map_err(|_| PyValueError::new_err(format!("Integer {v} out of u32 range")))?);
    }
    Ok(out)
}

fn validate_bess_common(
    dt: f64,
    rte: f64,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    reserve_f: f64,
    months: &[u8],
    hours: &[u8],
) -> PyResult<()> {
    if !dt.is_finite() || dt <= 0.0 {
        return Err(PyValueError::new_err("dt must be a positive finite number"));
    }
    if !rte.is_finite() || rte <= 0.0 || rte > 1.0 {
        return Err(PyValueError::new_err("rte must be finite in (0, 1]"));
    }
    let bounds = soc_min_f..=soc_max_f;
    if !(0.0..=1.0).contains(&soc_min_f)
        || !(0.0..=1.0).contains(&soc_max_f)
        || !bounds.contains(&soc_init_f)
        || !bounds.contains(&reserve_f)
    {
        return Err(PyValueError::new_err("Invalid SOC/reserve bounds"));
    }
    if let Some(&bad_m) = months.iter().find(|&&m| !(1..=12).contains(&m)) {
        return Err(PyValueError::new_err(format!("Month value {bad_m} out of range 1..=12")));
    }
    if let Some(&bad_h) = hours.iter().find(|&&h| h >= 24) {
        return Err(PyValueError::new_err(format!("Hour value {bad_h} out of range 0..=23")));
    }
    Ok(())
}

#[inline]
fn validate_hardware_pair(bess_kwh: f64, pcs_kw: f64) -> PyResult<()> {
    if !bess_kwh.is_finite() || bess_kwh < 0.0 {
        return Err(PyValueError::new_err("bess_kwh must be finite and >= 0"));
    }
    if !pcs_kw.is_finite() || pcs_kw < 0.0 {
        return Err(PyValueError::new_err("pcs_kw must be finite and >= 0"));
    }
    Ok(())
}

fn validate_strategy(strategy: u8) -> PyResult<()> {
    if !matches!(strategy, 0 | 3) {
        return Err(PyValueError::new_err("Expected self-consumption (0) or TOU peak shaving (3)"));
    }
    Ok(())
}

struct Interval {
    day: u32,
    month: usize,
    pv: f64,
    load: f64,
    clipped: f64,
    charge: bool,
    discharge: bool,
    grid_ceiling: f64,
}

struct Dispatch {
    intervals: Vec<Interval>,
    dt: f64,
    has_load: bool,
    soc_min: f64,
    soc_max: f64,
    soc_init: f64,
    reserve: f64,
    efficiency: f64,
    peak_limit: Option<f64>,
    max_daily_cycles: Option<f64>,
    sc_ratio_no_load: f64,
    max_load: f64,
}

fn validate_controls(
    margin: f64, ratio: f64, max_load: f64, peak_limit: Option<f64>,
    max_daily_cycles: Option<f64>, windows: &[u8], peaks: &[f64],
) -> PyResult<()> {
    if windows.len() != 13 * 48 || peaks.len() != 13 {
        return Err(PyValueError::new_err("Expected 624 window flags and 13 month peaks"));
    }
    if !margin.is_finite() || margin <= 0.0 || !(0.0..=1.0).contains(&ratio)
        || !max_load.is_finite() || max_load < 0.0
        || peak_limit.is_some_and(|limit| !limit.is_finite() || limit < 0.0)
        || max_daily_cycles.is_some_and(|cycles| !cycles.is_finite() || cycles <= 0.0)
        || peaks.iter().any(|peak| !peak.is_finite() || *peak < 0.0)
        || windows.iter().any(|flag| *flag > 3)
    {
        return Err(PyValueError::new_err("Invalid dispatch limits or windows"));
    }
    Ok(())
}

impl Dispatch {
    fn new(
        dt: f64, day_keys: &Bound<'_, PyAny>, weekends: &Bound<'_, PyAny>,
        months: &Bound<'_, PyAny>, hours: &Bound<'_, PyAny>, pv_kw: &Bound<'_, PyAny>,
        load_kw: &Bound<'_, PyAny>, clipped_kw: Option<&Bound<'_, PyAny>>, has_load: bool,
        soc_min: f64, soc_max: f64, soc_init: f64, reserve: f64, rte: f64,
        peak_limit: Option<f64>, max_daily_cycles: Option<f64>, margin: f64, has_dc: bool,
        sc_ratio_no_load: f64, windows: &[u8], peaks: Vec<f64>, max_load: f64,
    ) -> PyResult<Self> {
        validate_controls(margin, sc_ratio_no_load, max_load, peak_limit, max_daily_cycles, windows, &peaks)?;
        let days = extract_u32_vec(day_keys)?;
        let weekends = extract_u8_vec(weekends)?;
        let months = extract_u8_vec(months)?;
        let hours = extract_u8_vec(hours)?;
        let pv = extract_f64_vec(pv_kw)?;
        let load = extract_f64_vec(load_kw)?;
        let clipped = clipped_kw.map(extract_f64_vec).transpose()?;
        let lengths = [days.len(), weekends.len(), months.len(), hours.len(), load.len()];
        if pv.is_empty() || lengths.iter().any(|&len| len != pv.len())
            || clipped.as_ref().is_some_and(|series| series.len() != pv.len())
        {
            return Err(PyValueError::new_err("Expected aligned, nonempty series"));
        }
        validate_bess_common(dt, rte, soc_min, soc_max, soc_init, reserve, &months, &hours)?;
        if pv.iter().chain(&load).chain(clipped.iter().flatten()).any(|kw| !kw.is_finite() || *kw < 0.0)
            || weekends.iter().any(|flag| *flag > 1)
        {
            return Err(PyValueError::new_err("Invalid power sample or weekend flag"));
        }
        let mut intervals = Vec::with_capacity(pv.len());
        for index in 0..pv.len() {
            let month = months[index] as usize;
            let flag = windows[month * 48 + weekends[index] as usize * 24 + hours[index] as usize];
            let grid_ceiling = if clipped.is_some() {
                dc_charge_ceiling(peaks[month], margin, has_dc, peak_limit)
            } else if !has_dc {
                peak_limit.unwrap_or(f64::INFINITY)
            } else {
                (peaks[month] * margin).min(peak_limit.unwrap_or(f64::INFINITY))
            };
            intervals.push(Interval {
                day: days[index], month, pv: pv[index], load: if has_load { load[index] } else { 0.0 },
                clipped: clipped.as_ref().map_or(0.0, |series| series[index]),
                charge: flag & 1 != 0, discharge: flag & 2 != 0, grid_ceiling,
            });
        }
        Ok(Self {
            intervals, dt, has_load, soc_min, soc_max, soc_init, reserve, efficiency: rte.sqrt(),
            peak_limit, max_daily_cycles, sc_ratio_no_load, max_load,
        })
    }

    fn ac(&self, capacity: f64, power: f64, tou: bool, grid: bool) -> (Vec<f64>, Vec<f64>) {
        let mut battery = Battery::new(self, capacity);
        let mut totals = Totals::default();
        let peak = self.peak_limit.unwrap_or_else(|| (self.max_load - 0.85 * power).max(0.0));
        let dt = self.dt;
        for sample in &self.intervals {
            battery.start_day(sample.day);
            let direct = sample.pv.min(sample.load);
            let excess = sample.pv - direct;
            let net = sample.load - direct;
            let mut charge = 0.0;
            let mut discharge = 0.0;
            if !tou || net > peak || (sample.discharge && net > 0.0) {
                let (demand, floor) = if !tou {
                    (net, battery.minimum)
                } else if net > peak {
                    (net - peak, battery.minimum)
                } else {
                    (net, battery.reserve)
                };
                let available = battery.available(floor) * self.efficiency / dt;
                discharge = demand.min(power).min(available);
            }
            if net == 0.0 || (tou && net <= peak && !sample.discharge) {
                let headroom = if tou && grid && self.has_load && sample.charge {
                    (sample.grid_ceiling - net).max(0.0)
                } else {
                    0.0
                };
                charge = battery.charge((excess + headroom).min(power), dt * self.efficiency);
            }
            battery.discharge(discharge * dt / self.efficiency);
            let pv_charge = excess.min(charge);
            let grid_charge = charge - pv_charge;
            totals.record_grid(sample.month, net - discharge + grid_charge, grid_charge, dt);
            totals.record_pv(self, excess - pv_charge, direct + pv_charge);
            totals.charged += charge * dt;
            totals.discharged += discharge * dt;
            totals.pv_charge += pv_charge * dt;
        }
        totals.finish(battery, false)
    }

    fn dc(&self, capacity: f64, power: f64, tou: bool, grid: bool, inverter: Inverter) -> (Vec<f64>, Vec<f64>) {
        let mut battery = Battery::new(self, capacity);
        let mut totals = Totals::default();
        let mut stored_pv = 0.0;
        let peak = self.peak_limit.unwrap_or_else(|| (self.max_load - 0.5 * power).max(0.0));
        let dt = self.dt;
        let charge_factor = dt * inverter.dc_dc_eff * self.efficiency;
        let discharge_eff = self.efficiency * inverter.dc_dc_eff * inverter.inv_eff;
        for sample in &self.intervals {
            battery.start_day(sample.day);
            let (pv, clip) = inverter.split(sample.pv, sample.clipped);
            let direct = pv.min(sample.load);
            let surplus = pv - direct;
            let net = sample.load - direct;
            let recovered = battery.charge(clip.min(power), charge_factor);
            let mut remaining = (power - recovered).max(0.0);
            let mut diverted = 0.0;
            if !tou || sample.charge || (self.has_load && !sample.discharge) {
                diverted = battery.charge((surplus / inverter.inv_eff).min(remaining), charge_factor);
                remaining = (remaining - diverted).max(0.0);
            }
            stored_pv = (stored_pv + (recovered + diverted) * charge_factor).min(battery.soc);
            let pv_after = (pv - diverted * inverter.inv_eff).max(0.0);
            let mut grid_charge = 0.0;
            if tou && grid && self.has_load && sample.charge && pv_after <= 1e-9
                && diverted <= 1e-9 && recovered <= 1e-9
            {
                let headroom = (sample.grid_ceiling - net).max(0.0);
                let request = remaining.min(inverter.ac_limit_kw).min(headroom);
                grid_charge = battery.charge(request, charge_factor * inverter.inv_eff);
            }
            let mut discharge = 0.0;
            let mut pv_discharge = 0.0;
            if grid_charge <= 1e-9 && diverted <= 1e-9 && recovered <= 1e-9 && net > 0.0 {
                let limit = (inverter.ac_limit_kw - pv_after).max(0.0).min(power);
                let available = battery.available(battery.minimum) * discharge_eff / dt;
                let above_reserve = battery.available(battery.reserve) * discharge_eff / dt;
                if tou && net > peak {
                    discharge = (net - peak).min(available).min(limit);
                }
                if !tou || sample.discharge {
                    discharge = discharge.max(net.min(above_reserve).min(limit));
                }
                if discharge > 0.0 {
                    let fraction = (stored_pv / battery.soc).clamp(0.0, 1.0);
                    pv_discharge = discharge * fraction;
                    let drawn = discharge * dt / discharge_eff;
                    battery.discharge(drawn);
                    stored_pv = (stored_pv - drawn * fraction).max(0.0).min(battery.soc);
                }
            }
            totals.record_grid(sample.month, net - discharge + grid_charge, grid_charge, dt);
            let export = (surplus - diverted * inverter.inv_eff).max(0.0);
            totals.record_pv(self, export, direct + pv_discharge);
            totals.charged += (recovered + diverted + grid_charge * inverter.inv_eff) * dt;
            totals.discharged += discharge * dt;
            totals.pv_charge += (recovered + diverted) * dt;
            totals.clipping_recovered += recovered * dt;
            totals.baseline_clipped += clip * dt;
        }
        totals.finish(battery, true)
    }
}

struct Inverter {
    inv_eff: f64,
    dc_dc_eff: f64,
    ac_limit_kw: f64,
}

impl Inverter {
    fn split(&self, pv: f64, clipped: f64) -> (f64, f64) {
        if pv > self.ac_limit_kw {
            return (self.ac_limit_kw, clipped + (pv - self.ac_limit_kw) / self.inv_eff);
        }
        let restored = clipped.min((self.ac_limit_kw - pv) / self.inv_eff);
        (pv + restored * self.inv_eff, clipped - restored)
    }
}

struct Battery {
    soc: f64,
    minimum: f64,
    maximum: f64,
    reserve: f64,
    daily_cap: f64,
    day: Option<u32>,
    day_draw: f64,
    max_day_draw: f64,
    total_draw: f64,
}

impl Battery {
    fn new(dispatch: &Dispatch, capacity: f64) -> Self {
        let minimum = capacity * dispatch.soc_min;
        let maximum = capacity * dispatch.soc_max;
        let daily_cap = dispatch.max_daily_cycles.map_or(f64::INFINITY, |cycles| cycles * (maximum - minimum));
        Self {
            soc: capacity * dispatch.soc_init,
            minimum,
            maximum,
            reserve: capacity * dispatch.reserve, daily_cap, day: None, day_draw: 0.0,
            max_day_draw: 0.0, total_draw: 0.0,
        }
    }

    fn start_day(&mut self, day: u32) {
        if self.day != Some(day) {
            self.day = Some(day);
            self.day_draw = 0.0;
        }
    }

    fn available(&self, floor: f64) -> f64 {
        (self.soc - floor).min(self.daily_cap - self.day_draw).max(0.0)
    }

    fn charge(&mut self, request: f64, factor: f64) -> f64 {
        let accepted = request.min((self.maximum - self.soc) / factor);
        self.soc = (self.soc + accepted * factor).min(self.maximum);
        accepted
    }

    fn discharge(&mut self, drawn: f64) {
        self.soc = (self.soc - drawn).max(self.minimum);
        self.day_draw += drawn;
        self.total_draw += drawn;
        self.max_day_draw = self.max_day_draw.max(self.day_draw);
    }
}

#[derive(Default)]
struct Totals {
    exported: f64,
    imported: f64,
    self_consumed: f64,
    charged: f64,
    discharged: f64,
    pv_charge: f64,
    clipping_recovered: f64,
    baseline_clipped: f64,
    grid_charge: f64,
    peaks: [f64; 13],
}

impl Totals {
    fn record_grid(&mut self, month: usize, import: f64, charge: f64, dt: f64) {
        self.peaks[month] = self.peaks[month].max(import);
        self.imported += import * dt;
        self.grid_charge += charge * dt;
    }

    fn record_pv(&mut self, dispatch: &Dispatch, export: f64, consumed: f64) {
        let energy = export * dispatch.dt;
        if dispatch.has_load {
            self.exported += energy;
            self.self_consumed += consumed * dispatch.dt;
        } else {
            let allocated = energy * dispatch.sc_ratio_no_load;
            self.exported += energy - allocated;
            self.self_consumed += allocated;
        }
    }

    fn finish(self, battery: Battery, dc: bool) -> (Vec<f64>, Vec<f64>) {
        let mut energy = vec![self.exported, self.imported, self.self_consumed, self.charged,
            self.discharged, battery.total_draw, self.pv_charge];
        if dc {
            energy.extend([self.clipping_recovered, self.baseline_clipped]);
        }
        energy.extend([self.grid_charge, battery.max_day_draw]);
        (energy, self.peaks.to_vec())
    }
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn dispatch_tou_peak_shaving_rs(
    py: Python<'_>,
    dt: f64,
    day_keys: &Bound<'_, PyAny>,
    weekends: &Bound<'_, PyAny>,
    months: &Bound<'_, PyAny>,
    hours: &Bound<'_, PyAny>,
    pv_kw: &Bound<'_, PyAny>,
    load_kw: &Bound<'_, PyAny>,
    has_load: bool,
    bess_kwh: f64,
    pcs_kw: f64,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    reserve_f: f64,
    rte: f64,
    allow_grid_ch: bool,
    peak_limit_cfg: Option<f64>,
    max_daily_cycles: Option<f64>,
    margin: f64,
    has_dc: bool,
    sc_ratio_no_load: f64,
    win_flags: &[u8],
    base_month_peaks: Vec<f64>,
    max_load: f64,
) -> PyResult<(Vec<f64>, Vec<f64>)> {
    let dispatch = Dispatch::new(
        dt, day_keys, weekends, months, hours, pv_kw, load_kw, None, has_load,
        soc_min_f, soc_max_f, soc_init_f, reserve_f, rte, peak_limit_cfg, max_daily_cycles,
        margin, has_dc, sc_ratio_no_load, win_flags, base_month_peaks, max_load,
    )?;
    validate_hardware_pair(bess_kwh, pcs_kw)?;
    Ok(py.allow_threads(|| dispatch.ac(bess_kwh, pcs_kw, true, allow_grid_ch)))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn sweep_bess_batch_rs(
    py: Python<'_>,
    dt: f64,
    day_keys: &Bound<'_, PyAny>,
    weekends: &Bound<'_, PyAny>,
    months: &Bound<'_, PyAny>,
    hours: &Bound<'_, PyAny>,
    pv_kw: &Bound<'_, PyAny>,
    load_kw: &Bound<'_, PyAny>,
    has_load: bool,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    reserve_f: f64,
    rte: f64,
    peak_limit_cfg: Option<f64>,
    max_daily_cycles: Option<f64>,
    margin: f64,
    has_dc: bool,
    sc_ratio_no_load: f64,
    win_flags: &[u8],
    base_month_peaks: Vec<f64>,
    max_load: f64,
    candidates: Vec<(f64, f64, u8, bool)>,
) -> PyResult<Vec<(Vec<f64>, Vec<f64>)>> {
    let dispatch = Dispatch::new(
        dt, day_keys, weekends, months, hours, pv_kw, load_kw, None, has_load,
        soc_min_f, soc_max_f, soc_init_f, reserve_f, rte, peak_limit_cfg, max_daily_cycles,
        margin, has_dc, sc_ratio_no_load, win_flags, base_month_peaks, max_load,
    )?;
    for &(capacity, power, strategy, _) in &candidates {
        validate_hardware_pair(capacity, power)?;
        validate_strategy(strategy)?;
    }
    Ok(py.allow_threads(|| {
        candidates.par_iter().map(|&(capacity, power, strategy, grid)| {
            dispatch.ac(capacity, power, strategy == 3, grid)
        }).collect()
    }))
}

#[pyfunction]
#[allow(clippy::too_many_arguments)]
pub fn dispatch_dc_coupled_rs(
    py: Python<'_>,
    dt: f64,
    day_keys: &Bound<'_, PyAny>,
    weekends: &Bound<'_, PyAny>,
    months: &Bound<'_, PyAny>,
    hours: &Bound<'_, PyAny>,
    pv_kw: &Bound<'_, PyAny>,
    clipped_kw: &Bound<'_, PyAny>,
    load_kw: &Bound<'_, PyAny>,
    has_load: bool,
    bess_kwh: f64,
    pcs_kw: f64,
    soc_min_f: f64,
    soc_max_f: f64,
    soc_init_f: f64,
    reserve_f: f64,
    rte: f64,
    dc_dc_eff: f64,
    inv_eff: f64,
    ac_limit_kw: f64,
    allow_grid_ch: bool,
    peak_limit_cfg: Option<f64>,
    max_daily_cycles: Option<f64>,
    margin: f64,
    has_dc: bool,
    sc_ratio_no_load: f64,
    win_flags: &[u8],
    base_month_peaks: Vec<f64>,
    max_load: f64,
    strat_code: u8,
) -> PyResult<(Vec<f64>, Vec<f64>)> {
    let dispatch = Dispatch::new(
        dt, day_keys, weekends, months, hours, pv_kw, load_kw, Some(clipped_kw), has_load,
        soc_min_f, soc_max_f, soc_init_f, reserve_f, rte, peak_limit_cfg, max_daily_cycles,
        margin, has_dc, sc_ratio_no_load, win_flags, base_month_peaks, max_load,
    )?;
    validate_hardware_pair(bess_kwh, pcs_kw)?;
    validate_strategy(strat_code)?;
    if !(0.5..=1.0).contains(&dc_dc_eff) || !(0.5..=1.0).contains(&inv_eff)
        || !ac_limit_kw.is_finite() || ac_limit_kw < 0.0
    {
        return Err(PyValueError::new_err("Invalid converter efficiency or AC limit"));
    }
    let inverter = Inverter { inv_eff, dc_dc_eff, ac_limit_kw };
    Ok(py.allow_threads(|| dispatch.dc(bess_kwh, pcs_kw, strat_code == 3, allow_grid_ch, inverter)))
}

#[inline]
fn dc_charge_ceiling(base_pk: f64, margin: f64, has_dc: bool, peak_limit_cfg: Option<f64>) -> f64 {
    if !has_dc {
        return peak_limit_cfg.unwrap_or(f64::INFINITY);
    }
    let base_ceil = base_pk * margin;
    if base_pk > 0.0 {
        peak_limit_cfg.map_or(base_ceil, |limit| limit.min(base_ceil))
    } else {
        peak_limit_cfg.unwrap_or(base_ceil)
    }
}

#[cfg(test)]
mod regression_tests {
    use super::*;

    fn dispatch(samples: &[(u32, f64, f64)]) -> Dispatch {
        let intervals = samples.iter().map(|&(day, pv, load)| Interval {
            day, month: 1, pv, load, clipped: 0.0, charge: false, discharge: true,
            grid_ceiling: f64::INFINITY,
        }).collect();
        Dispatch {
            intervals, dt: 1.0, has_load: true, soc_min: 0.0, soc_max: 1.0, soc_init: 0.0,
            reserve: 0.0, efficiency: 1.0, peak_limit: Some(2.0), max_daily_cycles: None,
            sc_ratio_no_load: 0.0, max_load: 10.0,
        }
    }

    #[test]
    fn cycle_budget_resets_at_the_day_boundary_without_resetting_soc() {
        let mut plan = dispatch(&[(1, 8.0, 0.0), (1, 0.0, 6.0), (1, 0.0, 2.0), (2, 0.0, 5.0)]);
        plan.max_daily_cycles = Some(0.5);
        let (energy, peaks) = plan.ac(8.0, 8.0, false, false);
        assert_eq!(energy, [0.0, 5.0, 8.0, 8.0, 8.0, 8.0, 8.0, 0.0, 4.0]);
        assert_eq!(peaks[1], 2.0);
    }

    #[test]
    fn peak_shaving_can_draw_below_the_tou_reserve() {
        let mut plan = dispatch(&[(1, 0.0, 2.0), (1, 0.0, 6.0)]);
        plan.soc_init = 0.5;
        plan.reserve = 0.5;
        let (energy, peaks) = plan.ac(8.0, 4.0, true, false);
        assert_eq!(energy[4], 4.0);
        assert_eq!(peaks[1], 2.0);
    }

    #[test]
    fn clipped_power_fills_inverter_headroom_before_battery_recovery() {
        let inverter = Inverter { inv_eff: 0.8, dc_dc_eff: 1.0, ac_limit_kw: 8.0 };
        assert_eq!(inverter.split(4.0, 7.0), (8.0, 2.0));
        assert_eq!(inverter.split(12.0, 2.0), (8.0, 7.0));
        assert_eq!(inverter.split(0.0, 5.0), (4.0, 0.0));
    }

    #[test]
    fn explicit_grid_charge_ceiling_is_not_scaled_by_demand_margin() {
        assert_eq!(dc_charge_ceiling(100.0, 0.8, true, Some(60.0)), 60.0);
        assert_eq!(dc_charge_ceiling(100.0, 0.8, true, Some(90.0)), 80.0);
        assert_eq!(dc_charge_ceiling(100.0, 0.8, false, Some(90.0)), 90.0);
        assert_eq!(dc_charge_ceiling(0.0, 0.8, true, Some(60.0)), 60.0);
        assert_eq!(dc_charge_ceiling(100.0, 0.8, true, None), 80.0);
    }
}
