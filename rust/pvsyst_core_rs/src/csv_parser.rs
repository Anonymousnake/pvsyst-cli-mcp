//! Byte-level zero-copy columnar parser for PVsyst SFI result CSVs.
//!
//! - UTF-8 BOM / UTF-8 / legacy CP1252 decoding for headers & error messages
//! - Exact ASCII/SFI whitespace stripping (including `\x1c..\x1f` control separators)
//! - Exact `dd/mm/yy HH:MM` (1969..2068 POSIX two-digit year pivot) civil-date validation
//! - O(1) regular-cadence timestamp compression `(start_sec, regular_step_sec)`
//! - Returns raw little-endian IEEE-754 `f64` byte buffers per column so Python
//!   constructs `array('d')` via a single C `memcpy` (`array.frombytes`) with zero float boxing.

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::PyBytes;

#[inline]
fn is_sfi_ws(b: u8) -> bool {
    matches!(b, b' ' | b'\t' | b'\n' | b'\r' | 0x0b | 0x0c | 0x1c..=0x1f)
}

#[inline]
fn trim_sfi_ws(mut s: &[u8]) -> &[u8] {
    while let Some(&first) = s.first() {
        if is_sfi_ws(first) {
            s = &s[1..];
        } else {
            break;
        }
    }
    while let Some(&last) = s.last() {
        if is_sfi_ws(last) {
            s = &s[..s.len() - 1];
        } else {
            break;
        }
    }
    s
}

/// Decode bytes as UTF-8 if valid, otherwise map bytes 0x80..=0xFF using Windows-1252.
fn decode_utf8_or_cp1252(raw: &[u8]) -> String {
    if let Ok(s) = std::str::from_utf8(raw) {
        return s.to_owned();
    }
    // Windows-1252 C1 control range (0x80..=0x9F) mapping.
    const CP1252_C1: [char; 32] = [
        '\u{20AC}', '\u{FFFD}', '\u{201A}', '\u{0192}', '\u{201E}', '\u{2026}', '\u{2020}',
        '\u{2021}', '\u{02C6}', '\u{2030}', '\u{0160}', '\u{2039}', '\u{0152}', '\u{FFFD}',
        '\u{017D}', '\u{FFFD}', '\u{FFFD}', '\u{2018}', '\u{2019}', '\u{201C}', '\u{201D}',
        '\u{2022}', '\u{2013}', '\u{2014}', '\u{02DC}', '\u{2122}', '\u{0161}', '\u{203A}',
        '\u{0153}', '\u{FFFD}', '\u{017E}', '\u{0178}',
    ];
    let mut out = String::with_capacity(raw.len());
    for &b in raw {
        if b < 0x80 {
            out.push(b as char);
        } else if b < 0xA0 {
            out.push(CP1252_C1[(b - 0x80) as usize]);
        } else {
            out.push(b as char);
        }
    }
    out
}

/// Howard Hinnant's exact civil-date to days-since-1970-01-01 algorithm.
#[inline]
fn days_from_civil(year: i64, month: u32, day: u32) -> i64 {
    let y = year - if month <= 2 { 1 } else { 0 };
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = (y - era * 400) as u64;
    let m = month as u64;
    let d = day as u64;
    let doy = (153 * (if m > 2 { m - 3 } else { m + 9 }) + 2) / 5 + d - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe as i64 - 719468
}

#[inline]
fn is_leap_year(year: i64) -> bool {
    (year % 4 == 0 && year % 100 != 0) || (year % 400 == 0)
}

#[inline]
fn days_in_month(year: i64, month: u32) -> u32 {
    match month {
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        4 | 6 | 9 | 11 => 30,
        2 => if is_leap_year(year) { 29 } else { 28 },
        _ => 0,
    }
}

#[inline]
fn parse_2digits(a: u8, b: u8) -> Option<u32> {
    if a.is_ascii_digit() && b.is_ascii_digit() {
        Some(((a - b'0') as u32) * 10 + ((b - b'0') as u32))
    } else {
        None
    }
}

#[inline]
fn parse_1or2_digits(s: &[u8]) -> Option<u32> {
    match s.len() {
        1 if s[0].is_ascii_digit() => Some((s[0] - b'0') as u32),
        2 => parse_2digits(s[0], s[1]),
        _ => None,
    }
}

/// Parse `dd/mm/yy HH:MM` (also accepting 1-digit d/m/H/M as Python `strptime` does)
/// into naive epoch seconds since `1970-01-01 00:00:00`.
#[inline]
fn parse_sfi_timestamp_sec(s: &[u8]) -> Option<(i64, i64, u32, u32, u32, u32)> {
    let (day, month, yy, hour, minute) = if s.len() == 14
        && s[2] == b'/'
        && s[5] == b'/'
        && s[8] == b' '
        && s[11] == b':'
    {
        (
            parse_2digits(s[0], s[1])?,
            parse_2digits(s[3], s[4])?,
            parse_2digits(s[6], s[7])?,
            parse_2digits(s[9], s[10])?,
            parse_2digits(s[12], s[13])?,
        )
    } else {
        // Flexible fallback for strptime("%d/%m/%y %H:%M") single-digit & whitespace variants.
        let slash1 = s.iter().position(|&b| b == b'/')?;
        let rest1 = &s[slash1 + 1..];
        let slash2 = rest1.iter().position(|&b| b == b'/')?;
        let rest2 = &rest1[slash2 + 1..];
        // Any ASCII whitespace between date and time (e.g. space or tab).
        let sp = rest2.iter().position(|&b| is_sfi_ws(b))?;
        let time_part = trim_sfi_ws(&rest2[sp + 1..]);
        let colon = time_part.iter().position(|&b| b == b':')?;
        let yy_slice = &rest2[..sp];
        if yy_slice.len() != 2 {
            return None;
        }
        (
            parse_1or2_digits(&s[..slash1])?,
            parse_1or2_digits(&rest1[..slash2])?,
            parse_2digits(yy_slice[0], yy_slice[1])?,
            parse_1or2_digits(&time_part[..colon])?,
            parse_1or2_digits(&time_part[colon + 1..])?,
        )
    };
    let year = (if yy >= 69 { 1900 } else { 2000 }) + yy as i64;
    if !(1..=12).contains(&month) || day < 1 || day > days_in_month(year, month) {
        return None;
    }
    if hour > 23 || minute > 59 {
        return None;
    }
    let sec = days_from_civil(year, month, day) * 86400 + (hour as i64) * 3600 + (minute as i64) * 60;
    Some((sec, year, month, day, hour, minute))
}

#[inline]
fn parse_sfi_float(cell: &[u8]) -> Result<f64, ()> {
    let trimmed = trim_sfi_ws(cell);
    if trimmed.is_empty() {
        return Ok(f64::NAN);
    }
    fast_float2::parse::<f64, _>(trimmed).map_err(|_| ())
}

/// Detect whether `line` matches `^\s*date[;,]` (case-insensitive) and return the separator byte.
fn detect_date_header_sep(line: &[u8]) -> Option<u8> {
    let mut i = 0;
    while i < line.len() && is_sfi_ws(line[i]) {
        i += 1;
    }
    let rest = &line[i..];
    if rest.len() >= 5
        && rest[0..4].eq_ignore_ascii_case(b"date")
        && (rest[4] == b';' || rest[4] == b',')
    {
        Some(rest[4])
    } else {
        None
    }
}

/// Check if bytes can safely take the fast no-quote, no-bare-CR byte parser.
fn can_use_fast_byte_path(data: &[u8]) -> bool {
    let mut i = 0;
    let n = data.len();
    while i < n {
        let b = data[i];
        if b == b'"' {
            return false;
        }
        if b == b'\r' && (i + 1 >= n || data[i + 1] != b'\n') {
            return false;
        }
        i += 1;
    }
    true
}

#[inline]
fn has_non_ascii(slice: &[u8]) -> bool {
    slice.iter().any(|&b| b >= 0x80)
}

#[inline]
fn is_python_underscore_num(cell: &[u8]) -> bool {
    cell.contains(&b'_')
}

type ColumnarPyReturn<'py> = Option<(
    Vec<String>,
    Vec<Bound<'py, PyBytes>>,
    usize,
    i64,
    Option<i64>,
    Option<Bound<'py, PyBytes>>,
)>;

/// Parse raw SFI CSV bytes into columnar IEEE-754 little-endian `f64` byte buffers.
///
/// Returns `None` if the input exceeds `max_cells`, contains CSV quotes, bare CR line breaks,
/// non-ASCII header/data bytes, or Python-specific numeric literals (e.g. `1_000`) so Python can
/// fall back with 100% dialect, encoding, and budget parity.
#[pyfunction]
#[pyo3(signature = (raw, strict, strict_numeric, max_cells=4_000_000))]
pub fn parse_sfi_csv_columnar<'py>(
    py: Python<'py>,
    raw: &[u8],
    strict: bool,
    strict_numeric: bool,
    max_cells: usize,
) -> PyResult<ColumnarPyReturn<'py>> {
    let data = if raw.starts_with(&[0xEF, 0xBB, 0xBF]) {
        &raw[3..]
    } else {
        raw
    };
    if !can_use_fast_byte_path(data) || max_cells == 0 {
        return Ok(None);
    }

    enum FastOutcome {
        Fallback,
        Error(String),
        Parsed(Vec<String>, Vec<Vec<f64>>, usize, i64, Option<i64>, Option<Vec<i64>>),
    }

    // Release the GIL for the entire CPU-bound byte scan and float parsing!
    let outcome = py.allow_threads(|| -> FastOutcome {
        let mut lines = data.split(|&b| b == b'\n');
        let mut separator = b';';
        let mut headers: Vec<String> = Vec::new();
        let mut found_header = false;

        for raw_line in &mut lines {
            let line = raw_line.strip_suffix(b"\r").unwrap_or(raw_line);
            if let Some(sep) = detect_date_header_sep(line) {
                if has_non_ascii(line) {
                    return FastOutcome::Fallback;
                }
                separator = sep;
                headers = line
                    .split(|&b| b == sep)
                    .map(|part| decode_utf8_or_cp1252(trim_sfi_ws(part)))
                    .collect();
                // Skip the units line immediately following the date header.
                let _ = lines.next();
                found_header = true;
                break;
            }
        }
        if !found_header {
            return FastOutcome::Error("Missing SFI result header (date; or date,)".to_owned());
        }
        let n_headers = headers.len();
        if n_headers < 2 {
            return FastOutcome::Error("SFI result has no numeric columns".to_owned());
        }
        if n_headers > max_cells {
            return FastOutcome::Fallback;
        }
        let max_rows = max_cells / n_headers;
        let n_val_cols = n_headers - 1;
        // Heuristic initial capacity bounded tightly by `max_rows` to prevent sparse-wide OOM.
        let est_rows = (data.len() / (n_headers * 6).max(32))
            .min(max_rows.min(131_072))
            .max(1);
        let mut columns: Vec<Vec<f64>> = (0..n_val_cols).map(|_| Vec::with_capacity(est_rows)).collect();
        let mut row_vals: Vec<f64> = vec![f64::NAN; n_val_cols];

        let mut n_rows: usize = 0;
        let mut start_sec: i64 = 0;
        let mut prev_sec: i64 = 0;
        let mut step_sec: Option<i64> = None;
        let mut ts_arr: Option<Vec<i64>> = None;

        for raw_line in lines {
            let line = raw_line.strip_suffix(b"\r").unwrap_or(raw_line);
            if line.is_empty() {
                continue;
            }
            if has_non_ascii(line) {
                return FastOutcome::Fallback;
            }
            let mut parts = line.split(|&b| b == separator);
            let first_raw = match parts.next() {
                Some(p) => p,
                None => continue,
            };
            let first = trim_sfi_ws(first_raw);
            if first.is_empty() {
                // Skip completely blank/delimiter-only lines.
                if parts.clone().all(|p| trim_sfi_ws(p).is_empty()) {
                    continue;
                }
            }
            let (sec, year, month, day, hour, minute) = match parse_sfi_timestamp_sec(first) {
                Some(t) => t,
                None => {
                    if strict {
                        return FastOutcome::Error("Invalid timestamp or unexpected row after SFI header".to_owned());
                    }
                    continue;
                }
            };

            if n_rows >= max_rows {
                return FastOutcome::Fallback;
            }

            let mut col_idx: usize = 0;
            for part in parts {
                if col_idx >= n_val_cols {
                    if strict {
                        return FastOutcome::Error("Result row contains more values than its header".to_owned());
                    }
                    break;
                }
                if is_python_underscore_num(part) {
                    return FastOutcome::Fallback;
                }
                match parse_sfi_float(part) {
                    Ok(value) if !strict_numeric || value.is_finite() => row_vals[col_idx] = value,
                    _ if strict_numeric => {
                        return FastOutcome::Error(format!(
                            "Expected a finite value in column '{}' at timestamp {year:04}-{month:02}-{day:02} {hour:02}:{minute:02}:00",
                            headers[col_idx + 1]
                        ));
                    }
                    _ => row_vals[col_idx] = f64::NAN,
                }
                col_idx += 1;
            }
            if strict_numeric && col_idx < n_val_cols {
                return FastOutcome::Error(format!("Missing value in column '{}'", headers[col_idx + 1]));
            }
            while col_idx < n_val_cols {
                row_vals[col_idx] = f64::NAN;
                col_idx += 1;
            }

            if n_rows == 0 {
                start_sec = sec;
                prev_sec = sec;
            } else if let Some(ref mut arr) = ts_arr {
                arr.push(sec);
            } else {
                let delta = sec - prev_sec;
                if n_rows == 1 {
                    if delta > 0 {
                        step_sec = Some(delta);
                    } else {
                        ts_arr = Some(vec![start_sec, sec]);
                        step_sec = None;
                    }
                } else if Some(delta) != step_sec {
                    let st = step_sec.unwrap_or(0);
                    let mut arr = Vec::with_capacity(n_rows + 1);
                    for k in 0..n_rows {
                        arr.push(start_sec + (k as i64) * st);
                    }
                    arr.push(sec);
                    ts_arr = Some(arr);
                    step_sec = None;
                }
                prev_sec = sec;
            }

            for (col, &v) in columns.iter_mut().zip(row_vals.iter()) {
                col.push(v);
            }
            n_rows += 1;
        }

        if n_rows == 0 {
            return FastOutcome::Error("Result CSV contains no simulation rows".to_owned());
        }

        FastOutcome::Parsed(headers, columns, n_rows, start_sec, step_sec, ts_arr)
    });

    let (headers, columns, n_rows, start_sec, step_sec, ts_arr) = match outcome {
        FastOutcome::Fallback => return Ok(None),
        FastOutcome::Error(msg) => return Err(PyValueError::new_err(msg)),
        FastOutcome::Parsed(h, c, nr, s, st, ts) => (h, c, nr, s, st, ts),
    };

    let mut py_cols: Vec<Bound<'py, PyBytes>> = Vec::with_capacity(columns.len());
    for col in &columns {
        let byte_len = col.len() * std::mem::size_of::<f64>();
        // SAFETY: `f64` has no padding bytes and native endianness matches Python `array('d')`.
        let bytes_slice = unsafe { std::slice::from_raw_parts(col.as_ptr() as *const u8, byte_len) };
        py_cols.push(PyBytes::new(py, bytes_slice));
    }

    let py_ts = ts_arr.as_ref().map(|arr| {
        let byte_len = arr.len() * std::mem::size_of::<i64>();
        // SAFETY: `i64` has no padding bytes and native endianness matches Python `array('q')`.
        let bytes_slice = unsafe { std::slice::from_raw_parts(arr.as_ptr() as *const u8, byte_len) };
        PyBytes::new(py, bytes_slice)
    });

    Ok(Some((
        headers,
        py_cols,
        n_rows,
        start_sec,
        if py_ts.is_none() { step_sec } else { None },
        py_ts,
    )))
}

#[cfg(test)]
mod tests {
    use super::parse_sfi_timestamp_sec;

    #[test]
    fn timestamp_validates_leap_days_and_the_two_digit_year_boundary() {
        let before = parse_sfi_timestamp_sec(b"28/02/00 23:45").unwrap();
        let leap = parse_sfi_timestamp_sec(b"29/2/00 0:00").unwrap();
        assert_eq!(leap.0 - before.0, 900);
        assert_eq!(parse_sfi_timestamp_sec(b"31/12/68 23:59").unwrap().1, 2068);
        assert_eq!(parse_sfi_timestamp_sec(b"01/01/69 00:00").unwrap().1, 1969);
        assert!(parse_sfi_timestamp_sec(b"29/02/23 12:00").is_none());
        assert!(parse_sfi_timestamp_sec(b"01/01/24 24:00").is_none());
    }
}
