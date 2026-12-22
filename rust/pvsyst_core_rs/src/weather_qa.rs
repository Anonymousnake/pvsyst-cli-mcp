//! Zero-copy single-pass Rust weather CSV QA kernel (v0.31.0).
//!
//! Accelerates 8,760h / 35,040-row (15-min) / 105,120-row (5-min) PVsyst standard weather CSV
//! inspection (`weather/preparation.py:_inspect_weather`) with 100% parity:
//! - Exact strict decimal validation (`[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?`) via `fast_float2`
//! - Exact Shewchuk floating-point summation matching Python `math.fsum` to 0 ULP
//! - O(1) bitset coverage & chronological missing-timestamp enumeration (zero Python `datetime` churn)
//! - Seamless automatic fallback (`Ok(None)`) whenever CSV quotes or bare CR line endings appear.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use std::collections::{BTreeSet, HashSet};

/// Shewchuk exact floating-point sum (bit-identical to Python `math.fsum`).
#[derive(Default, Clone)]
struct ShewchukSum {
    partials: Vec<f64>,
    count: usize,
    overflowed: bool,
}

impl ShewchukSum {
    #[inline]
    fn add(&mut self, mut x: f64) {
        self.count += 1;
        if !x.is_finite() {
            self.overflowed = true;
            return;
        }
        let mut i = 0usize;
        let len = self.partials.len();
        for j in 0..len {
            let mut y = self.partials[j];
            if x.abs() < y.abs() {
                std::mem::swap(&mut x, &mut y);
            }
            let hi = x + y;
            if !hi.is_finite() {
                self.overflowed = true;
                return;
            }
            let lo = y - (hi - x);
            if lo != 0.0 {
                self.partials[i] = lo;
                i += 1;
            }
            x = hi;
        }
        self.partials.truncate(i);
        if x != 0.0 {
            self.partials.push(x);
        }
    }

    fn finish(&self) -> Result<Option<f64>, ()> {
        if self.count == 0 {
            return Ok(None);
        }
        if self.overflowed {
            return Err(());
        }
        let n = self.partials.len();
        if n == 0 {
            return Ok(Some(0.0));
        }
        // Standard Shewchuk half-even rounding termination matching CPython math_fsum
        let mut hi = self.partials[n - 1];
        let mut lo = 0.0_f64;
        let mut idx = n - 1;
        while idx > 0 {
            idx -= 1;
            let x = hi;
            let y = self.partials[idx];
            hi = x + y;
            if !hi.is_finite() {
                return Err(());
            }
            let yr = hi - x;
            lo = y - yr;
            if lo != 0.0 {
                break;
            }
        }
        if idx > 0
            && ((lo < 0.0 && self.partials[idx - 1] < 0.0)
                || (lo > 0.0 && self.partials[idx - 1] > 0.0))
        {
            let y = lo * 2.0;
            let x = hi + y;
            if x - hi == y {
                hi = x;
            }
        }
        if !hi.is_finite() {
            return Err(());
        }
        Ok(Some(hi))
    }
}

#[inline]
fn is_leap(year: u16) -> bool {
    let y = year as u32;
    (y % 4 == 0 && y % 100 != 0) || (y % 400 == 0)
}

#[inline]
fn days_in_month(year: u16, month: u8) -> u8 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => if is_leap(year) { 29 } else { 28 },
        _ => 0,
    }
}

#[inline]
fn day_of_year_0(year: u16, month: u8, day: u8) -> usize {
    const CUM_NORM: [usize; 12] = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334];
    const CUM_LEAP: [usize; 12] = [0, 31, 60, 91, 121, 152, 182, 213, 244, 274, 305, 335];
    let cum = if is_leap(year) { &CUM_LEAP } else { &CUM_NORM };
    cum[(month - 1) as usize] + (day - 1) as usize
}

#[inline]
fn encode_ts(year: u16, month: u8, day: u8, hour: u8, minute: u8) -> u64 {
    (((((year as u64) << 4) | (month as u64)) << 5) | (day as u64)) << 11
        | (((hour as u64) << 6) | (minute as u64))
}

#[inline]
fn decode_ts_str(key: u64) -> String {
    let minute = (key & 0x3F) as u8;
    let hour = ((key >> 6) & 0x1F) as u8;
    let day = ((key >> 11) & 0x1F) as u8;
    let month = ((key >> 16) & 0x0F) as u8;
    let year = (key >> 20) as u16;
    format!("{year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:00")
}

#[inline]
fn parse_int_field(s: &str) -> Result<u16, &'static str> {
    let bytes = s.as_bytes();
    if bytes.is_empty() || bytes.len() > 4 {
        return Err("expected an integer date field");
    }
    let mut val: u16 = 0;
    for &b in bytes {
        if !b.is_ascii_digit() {
            return Err("expected an integer date field");
        }
        val = val * 10 + (b - b'0') as u16;
    }
    Ok(val)
}

/// Exact match for `r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?"`.
#[inline]
fn is_strict_decimal(bytes: &[u8]) -> bool {
    let n = bytes.len();
    if n == 0 {
        return false;
    }
    let mut i = 0;
    if bytes[i] == b'+' || bytes[i] == b'-' {
        i += 1;
        if i >= n {
            return false;
        }
    }
    let mut has_digits = false;
    while i < n && bytes[i].is_ascii_digit() {
        has_digits = true;
        i += 1;
    }
    if i < n && bytes[i] == b'.' {
        i += 1;
        while i < n && bytes[i].is_ascii_digit() {
            has_digits = true;
            i += 1;
        }
    }
    if !has_digits {
        return false;
    }
    if i < n && (bytes[i] == b'e' || bytes[i] == b'E') {
        i += 1;
        if i < n && (bytes[i] == b'+' || bytes[i] == b'-') {
            i += 1;
        }
        let exp_start = i;
        while i < n && bytes[i].is_ascii_digit() {
            i += 1;
        }
        if i == exp_start {
            return false;
        }
    }
    i == n
}

#[inline]
fn parse_strict_number(s: &str) -> Result<f64, &'static str> {
    let bytes = s.as_bytes();
    if !is_strict_decimal(bytes) {
        return Err("expected a finite decimal number");
    }
    match fast_float2::parse::<f64, _>(bytes) {
        Ok(v) if v.is_finite() => Ok(v),
        _ => Err("expected a finite decimal number"),
    }
}

/// Numeric column spec:
/// `(col_idx, name, rule_flags, scale_opt, month_slot)`
/// - `rule_flags`: bit 0 = non-negative, bit 1 = RH <= 100, bit 2 = Tamb > -273.15
/// - `month_slot`: 0 = none, 1 = GHI, 2 = DHI, 3 = Tamb
type NumColSpec = (usize, String, u8, Option<f64>, u8);

/// Return payload nested into 3 sub-tuples (PyO3 tuple arity <= 12):
/// `(counts_and_bounds, coverage, monthly_and_issues)`
#[allow(clippy::type_complexity)]
pub type WeatherQaResult = (
    (usize, usize, usize, usize, usize, Option<String>, Option<String>, Option<u16>),
    (usize, usize, usize, Vec<String>, bool),
    (Vec<usize>, Vec<(usize, Option<f64>)>, Vec<(usize, Option<f64>)>, Vec<(usize, Option<f64>)>, Vec<String>, usize),
);

/// Single-pass zero-copy Rust QA scanner for unquoted PVsyst standard hourly/sub-hourly weather CSVs.
///
/// Returns `Ok(None)` if quotes or bare CR line endings exist in the data section so Python can
/// fall back seamlessly to `csv.reader(strict=True)` with zero behavioral divergence.
#[pyfunction]
#[pyo3(signature = (text, skip_lines, sep_char, n_cols, max_rows, resolved_step, meta_year, expected_year, year_col, month_col, day_col, hour_col, minute_col, num_cols, ghi_scale, dhi_scale, initial_issue_count, initial_issues_len))]
#[allow(clippy::too_many_arguments)]
pub fn inspect_weather_csv_rows_rs(
    text: &str,
    skip_lines: usize,
    sep_char: char,
    n_cols: usize,
    max_rows: usize,
    resolved_step: u16,
    meta_year: Option<u16>,
    expected_year: Option<u16>,
    year_col: Option<usize>,
    month_col: usize,
    day_col: usize,
    hour_col: usize,
    minute_col: Option<usize>,
    num_cols: Vec<NumColSpec>,
    ghi_scale: Option<f64>,
    dhi_scale: Option<f64>,
    initial_issue_count: usize,
    initial_issues_len: usize,
) -> PyResult<Option<WeatherQaResult>> {
    inspect_weather_csv_rows_inner(
        text, skip_lines, sep_char, n_cols, max_rows, resolved_step, meta_year, expected_year,
        year_col, month_col, day_col, hour_col, minute_col, num_cols, ghi_scale, dhi_scale,
        initial_issue_count, initial_issues_len,
    )
    .map_err(PyValueError::new_err)
}

#[allow(clippy::too_many_arguments)]
fn inspect_weather_csv_rows_inner(
    text: &str,
    skip_lines: usize,
    sep_char: char,
    n_cols: usize,
    max_rows: usize,
    resolved_step: u16,
    meta_year: Option<u16>,
    expected_year: Option<u16>,
    year_col: Option<usize>,
    month_col: usize,
    day_col: usize,
    hour_col: usize,
    minute_col: Option<usize>,
    num_cols: Vec<NumColSpec>,
    ghi_scale: Option<f64>,
    dhi_scale: Option<f64>,
    initial_issue_count: usize,
    initial_issues_len: usize,
) -> Result<Option<WeatherQaResult>, String> {
    if !sep_char.is_ascii() {
        return Ok(None);
    }
    let sep_byte = sep_char as u8;
    let bytes = text.as_bytes();

    // Advance past `skip_lines` header/unit lines (checking for bare CR or quotes)
    let mut pos = 0usize;
    let mut skipped = 0usize;
    while skipped < skip_lines && pos < bytes.len() {
        if bytes[pos] == b'\r' {
            if pos + 1 < bytes.len() && bytes[pos + 1] == b'\n' {
                pos += 2;
                skipped += 1;
                continue;
            } else {
                // Bare CR line ending -> let Python csv.reader handle it identically
                return Ok(None);
            }
        }
        if bytes[pos] == b'\n' {
            skipped += 1;
        }
        pos += 1;
    }

    // Fast byte scan over data section: if any quote `"`, non-ASCII byte (localized digits), or bare `\r` exists,
    // delegate seamlessly to Python csv.reader + Unicode decimal parser for 100% parity.
    let data_slice = &text[pos..];
    let dbytes = data_slice.as_bytes();
    for i in 0..dbytes.len() {
        let b = dbytes[i];
        if b == b'"' || !b.is_ascii() {
            return Ok(None);
        }
        if b == b'\r' && (i + 1 >= dbytes.len() || dbytes[i + 1] != b'\n') {
            return Ok(None);
        }
    }

    let step_u16 = resolved_step.max(1);
    let use_bitset = resolved_step > 0 && resolved_step <= 1440 && 1440 % resolved_step == 0;
    let slots_per_day = if use_bitset { 1440usize / step_u16 as usize } else { 0 };
    let bitset_year_hint = expected_year.or(meta_year);
    let max_slots = 366usize * slots_per_day;
    let mut bitset = if use_bitset { vec![0u64; (max_slots + 63) / 64] } else { Vec::new() };
    let mut active_bitset_year: Option<u16> = bitset_year_hint;
    let mut extra_seen: HashSet<u64> = HashSet::new();
    let mut unique_count = 0usize;

    let mut rows = 0usize;
    let mut duplicates = 0usize;
    let mut out_of_order = 0usize;
    let mut off_grid = 0usize;
    let mut invalid_dates = 0usize;
    let mut first_key: Option<u64> = None;
    let mut last_key: Option<u64> = None;
    let mut prev_key: Option<u64> = None;
    let mut years_set: BTreeSet<u16> = BTreeSet::new();

    let mut month_rows = [0usize; 12];
    let mut month_ghi: [ShewchukSum; 12] = std::array::from_fn(|_| ShewchukSum::default());
    let mut month_dhi: [ShewchukSum; 12] = std::array::from_fn(|_| ShewchukSum::default());
    let mut month_tamb: [ShewchukSum; 12] = std::array::from_fn(|_| ShewchukSum::default());
    let mut tamb_extreme = false;

    let mut issues: Vec<String> = Vec::new();
    let mut issue_count = initial_issue_count;
    let max_new_issues = 50usize.saturating_sub(initial_issues_len);
    let mut push_issue = |msg: String| {
        issue_count += 1;
        if issues.len() < max_new_issues {
            issues.push(msg);
        }
    };

    let mut cells: Vec<&str> = Vec::with_capacity(n_cols + 4);
    let mut line_num = skip_lines;
    let mut line_start = 0usize;

    while line_start < dbytes.len() {
        line_num += 1;
        let mut line_end = line_start;
        while line_end < dbytes.len() && dbytes[line_end] != b'\n' {
            line_end += 1;
        }
        let next_start = if line_end < dbytes.len() { line_end + 1 } else { line_end };
        let mut raw_end = line_end;
        if raw_end > line_start && dbytes[raw_end - 1] == b'\r' {
            raw_end -= 1;
        }
        let line_str = &data_slice[line_start..raw_end];
        line_start = next_start;

        // Split on separator & trim each cell
        cells.clear();
        let mut c_start = 0usize;
        let lbytes = line_str.as_bytes();
        for i in 0..lbytes.len() {
            if lbytes[i] == sep_byte {
                cells.push(line_str[c_start..i].trim());
                c_start = i + 1;
            }
        }
        cells.push(line_str[c_start..].trim());

        if !cells.iter().any(|c| !c.is_empty()) {
            continue;
        }
        rows += 1;
        if rows > max_rows {
            return Err(format!(
                "Weather CSV exceeds the {max_rows}-row single-year reader limit"
            ));
        }

        while cells.len() > n_cols && cells.last().is_some_and(|c| c.is_empty()) {
            cells.pop();
        }
        if cells.len() != n_cols {
            push_issue(format!("Line {line_num}: data width differs from column header"));
            invalid_dates += 1;
            continue;
        }

        // Date parsing & validation
        let mut stamp_month: Option<usize> = None;
        let date_res: Result<(u16, u8, u8, u8, u8), &'static str> = (|| {
            let y_val = match year_col {
                Some(ci) => parse_int_field(cells[ci])?,
                None => match meta_year {
                    Some(my) => my,
                    None => return Err("year outside 1..9998"),
                },
            };
            if !(1..=9998).contains(&y_val) {
                return Err("year outside 1..9998");
            }
            if let Some(my) = meta_year {
                if y_val != my {
                    push_issue(format!("Line {line_num}: data year differs from #Year"));
                }
            }
            let m_u16 = parse_int_field(cells[month_col])?;
            let d_u16 = parse_int_field(cells[day_col])?;
            let h_u16 = parse_int_field(cells[hour_col])?;
            let min_u16 = match minute_col {
                Some(mi) => parse_int_field(cells[mi])?,
                None => 0u16,
            };
            if !(1..=12).contains(&m_u16) {
                return Err("month must be in 1..12");
            }
            let m = m_u16 as u8;
            let dim = days_in_month(y_val, m) as u16;
            if d_u16 < 1 || d_u16 > dim {
                return Err("day is out of range for month");
            }
            if h_u16 > 23 {
                return Err("hour must be in 0..23");
            }
            if min_u16 > 59 {
                return Err("minute must be in 0..59");
            }
            Ok((y_val, m, d_u16 as u8, h_u16 as u8, min_u16 as u8))
        })();

        match date_res {
            Ok((y, m, d, hr, mn)) => {
                years_set.insert(y);
                let key = encode_ts(y, m, d, hr, mn);
                if active_bitset_year.is_none() {
                    active_bitset_year = Some(y);
                }
                let min_of_day = (hr as u16) * 60 + mn as u16;
                let is_dup = if use_bitset && active_bitset_year == Some(y) && min_of_day % step_u16 == 0 {
                    let doy = day_of_year_0(y, m, d);
                    let slot = doy * slots_per_day + (min_of_day / step_u16) as usize;
                    let word = slot >> 6;
                    let mask = 1u64 << (slot & 63);
                    let already = (bitset[word] & mask) != 0;
                    if !already {
                        bitset[word] |= mask;
                        unique_count += 1;
                    }
                    already
                } else {
                    let inserted = extra_seen.insert(key);
                    if inserted {
                        unique_count += 1;
                    }
                    !inserted
                };
                if is_dup {
                    duplicates += 1;
                }
                if prev_key.is_some_and(|p| key <= p) {
                    out_of_order += 1;
                }
                // Python reports off-grid by minute-of-hour, independently of coverage.
                if (mn as u16) % step_u16 != 0 {
                    off_grid += 1;
                }
                first_key = Some(match first_key {
                    Some(fk) => fk.min(key),
                    None => key,
                });
                last_key = Some(match last_key {
                    Some(lk) => lk.max(key),
                    None => key,
                });
                prev_key = Some(key);
                let m_idx = (m - 1) as usize;
                month_rows[m_idx] += 1;
                stamp_month = Some(m_idx);
            }
            Err(err_msg) => {
                invalid_dates += 1;
                push_issue(format!("Line {line_num}: invalid date ({err_msg})"));
            }
        }

        // Numeric column parsing (already sorted alphabetically by column name)
        let mut ghi_val: Option<f64> = None;
        let mut dhi_val: Option<f64> = None;
        let mut tamb_val: Option<f64> = None;
        for (ci, name, flags, scale_opt, mslot) in &num_cols {
            let cell = cells[*ci];
            match parse_strict_number(cell) {
                Ok(v) => {
                    if (flags & 1) != 0 && v < 0.0 {
                        push_issue(format!("Line {line_num}: {name} must not be negative"));
                        continue;
                    }
                    if (flags & 2) != 0 && v > 100.0 {
                        push_issue(format!("Line {line_num}: {name} must not exceed 100 percent"));
                        continue;
                    }
                    if (flags & 4) != 0 && v <= -273.15 {
                        push_issue(format!("Line {line_num}: {name} must be above absolute zero"));
                        continue;
                    }
                    match *mslot {
                        1 => ghi_val = Some(v),
                        2 => dhi_val = Some(v),
                        3 => {
                            if scale_opt.is_some() {
                                tamb_val = Some(v);
                            }
                        }
                        _ => {}
                    }
                }
                Err(e) => {
                    push_issue(format!("Line {line_num}: {name} {e}"));
                }
            }
        }

        if let (Some(gv), Some(dv), Some(gs), Some(ds)) = (ghi_val, dhi_val, ghi_scale, dhi_scale) {
            if dv * ds > gv * gs + 1e-9 {
                push_issue(format!("Line {line_num}: DHI exceeds GHI after unit conversion"));
            }
        }

        if let Some(m_idx) = stamp_month {
            if let (Some(gv), Some(gs)) = (ghi_val, ghi_scale) {
                month_ghi[m_idx].add(gv * gs);
            }
            if let (Some(dv), Some(ds)) = (dhi_val, dhi_scale) {
                month_dhi[m_idx].add(dv * ds);
            }
            if let Some(tv) = tamb_val {
                if !(-60.0..=60.0).contains(&tv) {
                    tamb_extreme = true;
                }
                month_tamb[m_idx].add(tv);
            }
        }
    }

    // Coverage resolution
    let resolved_year = expected_year.or_else(|| {
        if meta_year.is_none() && years_set.len() == 1 {
            years_set.iter().next().copied()
        } else {
            meta_year
        }
    });

    let mut expected_rows = 0usize;
    let mut missing_count = 0usize;
    let unexpected_count: usize;
    let mut missing_examples: Vec<String> = Vec::new();

    if let Some(y) = resolved_year {
        let days = if is_leap(y) { 366usize } else { 365usize };
        // Python enumerates a fixed count of steps from Jan 1, not a new grid each hour.
        expected_rows = if resolved_step == 0 { 0 } else { days * (1440 / step_u16 as usize) };
        let covered_by_bitset = use_bitset && active_bitset_year == Some(y);
        let mut slot = 0usize;
        let mut day_start = 0usize;
        for m in 1u8..=12 {
            for d in 1u8..=days_in_month(y, m) {
                while slot < expected_rows && slot * (step_u16 as usize) < day_start + 1440 {
                    let minute = slot * (step_u16 as usize) - day_start;
                    let (hr, mn) = ((minute / 60) as u8, (minute % 60) as u8);
                    let present = if covered_by_bitset {
                        (bitset[slot >> 6] & (1u64 << (slot & 63))) != 0
                    } else {
                        extra_seen.contains(&encode_ts(y, m, d, hr, mn))
                    };
                    if !present {
                        missing_count += 1;
                        if missing_examples.len() < 12 {
                            missing_examples.push(format!("{y:04}-{m:02}-{d:02} {hr:02}:{mn:02}:00"));
                        }
                    }
                    slot += 1;
                }
                day_start += 1440;
            }
        }
        let matched = expected_rows.saturating_sub(missing_count);
        unexpected_count = unique_count.saturating_sub(matched);
    } else {
        unexpected_count = unique_count;
    }

    // Finalize exact monthly Shewchuk sums
    let mut out_ghi = Vec::with_capacity(12);
    let mut out_dhi = Vec::with_capacity(12);
    let mut out_tamb = Vec::with_capacity(12);
    for m_idx in 0..12 {
        let g_sum = month_ghi[m_idx]
            .finish()
            .map_err(|_| "Monthly arithmetic exceeds finite numeric range".to_string())?;
        let d_sum = month_dhi[m_idx]
            .finish()
            .map_err(|_| "Monthly arithmetic exceeds finite numeric range".to_string())?;
        let t_sum = month_tamb[m_idx]
            .finish()
            .map_err(|_| "Monthly arithmetic exceeds finite numeric range".to_string())?;
        let t_mean = match t_sum {
            Some(s) => {
                let mv = s / (month_tamb[m_idx].count as f64);
                if !mv.is_finite() {
                    return Err("Monthly arithmetic exceeds finite numeric range".to_string());
                }
                Some(mv)
            }
            None => None,
        };
        out_ghi.push((month_ghi[m_idx].count, g_sum));
        out_dhi.push((month_dhi[m_idx].count, d_sum));
        out_tamb.push((month_tamb[m_idx].count, t_mean));
    }

    Ok(Some((
        (
            rows,
            duplicates,
            out_of_order,
            off_grid,
            invalid_dates,
            first_key.map(decode_ts_str),
            last_key.map(decode_ts_str),
            resolved_year,
        ),
        (
            expected_rows,
            missing_count,
            unexpected_count,
            missing_examples,
            tamb_extreme,
        ),
        (
            month_rows.to_vec(),
            out_ghi,
            out_dhi,
            out_tamb,
            issues,
            issue_count,
        ),
    )))
}

#[cfg(test)]
mod regression_tests {
    use super::*;

    fn inspect(step: u16, csv: &str) -> WeatherQaResult {
        inspect_weather_csv_rows_inner(csv, 0, ',', 4, 100, step, Some(2023), None,
            None, 0, 1, 2, Some(3), vec![], None, None, 0, 0)
            .unwrap().unwrap()
    }

    #[test]
    fn multi_day_step_uses_timestamp_set() {
        let (counts, coverage, _) = inspect(2880, "1,1,0,0\n1,1,1,0\n1,1,1,0\n");
        assert_eq!(counts.1, 1);
        assert_eq!((coverage.0, coverage.1, coverage.2), (0, 0, 2));
    }

    #[test]
    fn cross_hour_slots_do_not_alias_and_off_grid_matches_python() {
        for (step, csv, matched, off_grid) in [
            (90, "1,1,0,0\n1,1,1,30\n1,1,2,0\n1,1,3,0\n1,1,3,0\n", 3, 1),
            (45, "1,1,0,45\n1,1,1,0\n1,1,1,30\n1,1,3,0\n1,1,3,0\n", 3, 1),
            (100, "1,1,0,0\n1,1,1,40\n1,2,1,0\n1,2,1,0\n", 3, 1),
        ] {
            let (counts, coverage, _) = inspect(step, csv);
            assert_eq!((counts.1, counts.3), (1, off_grid));
            assert_eq!(coverage.0, 365 * (1440 / step as usize));
            assert_eq!(coverage.0 - coverage.1, matched);
            assert_eq!(coverage.2, counts.0 - 1 - matched);
        }
    }
}
