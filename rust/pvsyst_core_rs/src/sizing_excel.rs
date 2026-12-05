//! Rayon-parallel full-catalog electrical sizing search & zero-crate pure-Rust OpenXML
//! `<worksheet>` / `<sheetData>` streaming Excel sheet serializer (v0.28.0).

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use rayon::prelude::*;
use std::fmt::Write as FmtWrite;

/// Input tuple per inverter candidate for batch catalog electrical sizing search:
/// `(pnom_ac_kw, vmpp_min, vmpp_max, vabs_max, vnom_eff, nb_mppt, nb_inputs, idc_per_mppt, isc_per_mppt, idc_max_total_opt)`
type OndBatchTuple = (
    f64,
    f64,
    f64,
    f64,
    f64,
    usize,
    usize,
    f64,
    f64,
    Option<f64>,
);

/// Result tuple for one feasible inverter configuration:
/// `(cand_idx, n_inv, n_ser, n_str, actual_dc_kw, actual_ac_kw, dc_ac, cap_err_pct, cost, max_str_per_mppt)`
type SizingHit = (
    usize,
    usize,
    usize,
    usize,
    f64,
    f64,
    f64,
    f64,
    f64,
    usize,
);

#[inline]
fn solve_single_ond_inner(
    n_inv_min: usize,
    n_inv_max: usize,
    n_series_min: usize,
    n_series_max: usize,
    max_strings_per_inv: usize,
    nb_mppt: usize,
    pnom_ac_kw: f64,
    pnom_w: f64,
    vmp_v: f64,
    vnom_eff: f64,
    target_dc_kw: f64,
    target_dc_ac: f64,
    min_dc_ac_ratio: f64,
    max_dc_ac_ratio: f64,
    capacity_tolerance_pct: f64,
    orientation_count: usize,
) -> Option<(usize, usize, usize, f64, f64, f64, f64, f64)> {
    let mut best: Option<(usize, usize, usize, f64, f64, f64, f64, f64)> = None;
    let mut best_cost = f64::INFINITY;
    let denom_vnom = vnom_eff.max(1.0);
    let denom_ratio = target_dc_ac.max(0.1);
    let denom_cap_tol = capacity_tolerance_pct.max(1.0);

    for n_inv in n_inv_min..=n_inv_max {
        let ac_total_kw = (n_inv as f64) * pnom_ac_kw;
        if ac_total_kw <= 0.0 {
            continue;
        }
        let inv_target_dc = target_dc_kw / (n_inv as f64);
        for n_ser in n_series_min..=n_series_max {
            let str_kw = ((n_ser as f64) * pnom_w) / 1000.0;
            if str_kw <= 0.0 {
                continue;
            }
            let ideal_str = inv_target_dc / str_kw;
            let lo_str = (ideal_str.floor() as isize - 2).max(1) as usize;
            let hi_str = ((ideal_str.ceil() as isize + 2).max(1) as usize).min(max_strings_per_inv);
            if lo_str > hi_str {
                continue;
            }
            let vmp_stc_str = (n_ser as f64) * vmp_v;
            let v_err = (vmp_stc_str - vnom_eff).abs() / denom_vnom;

            for n_str in lo_str..=hi_str {
                if n_inv.saturating_mul(n_str) < orientation_count {
                    continue;
                }
                let dc_total_kw = (n_inv as f64) * (n_str as f64) * str_kw;
                let cap_err_pct = (dc_total_kw - target_dc_kw).abs() / target_dc_kw * 100.0;
                if cap_err_pct > capacity_tolerance_pct + 1e-9 {
                    continue;
                }
                let dc_ac = dc_total_kw / ac_total_kw;
                if dc_ac < min_dc_ac_ratio - 1e-9 || dc_ac > max_dc_ac_ratio + 1e-9 {
                    continue;
                }
                let ratio_err = (dc_ac - target_dc_ac).abs() / denom_ratio;
                let cap_err = cap_err_pct / denom_cap_tol;
                let asym_pen = if n_str % nb_mppt != 0 && n_str > nb_mppt {
                    0.05
                } else {
                    0.0
                };
                let cost = 0.45 * v_err + 0.30 * cap_err + 0.20 * ratio_err + asym_pen;
                if cost < best_cost {
                    best_cost = cost;
                    best = Some((n_inv, n_ser, n_str, dc_total_kw, ac_total_kw, dc_ac, cap_err_pct, cost));
                }
            }
        }
    }
    best
}

/// Exact Rust acceleration of the inner `(n_inv, n_series, n_strings)` combinatorial optimizer in
/// `engineering/catalog_selection.py:_evaluate_ond_candidate`.
#[pyfunction]
#[pyo3(signature = (n_inv_min, n_inv_max, n_series_min, n_series_max, max_strings_per_inv, nb_mppt, pnom_ac_kw, pnom_w, vmp_v, vnom_eff, target_dc_kw, target_dc_ac, min_dc_ac_ratio, max_dc_ac_ratio, capacity_tolerance_pct, orientation_count))]
pub fn find_best_ond_config_rs(
    n_inv_min: usize,
    n_inv_max: usize,
    n_series_min: usize,
    n_series_max: usize,
    max_strings_per_inv: usize,
    nb_mppt: usize,
    pnom_ac_kw: f64,
    pnom_w: f64,
    vmp_v: f64,
    vnom_eff: f64,
    target_dc_kw: f64,
    target_dc_ac: f64,
    min_dc_ac_ratio: f64,
    max_dc_ac_ratio: f64,
    capacity_tolerance_pct: f64,
    orientation_count: usize,
) -> PyResult<Option<(usize, usize, usize, f64, f64, f64, f64, f64)>> {
    if nb_mppt == 0 || target_dc_kw <= 0.0 || !target_dc_kw.is_finite() {
        return Err(PyValueError::new_err("nb_mppt and target_dc_kw must be positive finite"));
    }
    Ok(solve_single_ond_inner(
        n_inv_min,
        n_inv_max,
        n_series_min,
        n_series_max,
        max_strings_per_inv,
        nb_mppt,
        pnom_ac_kw,
        pnom_w,
        vmp_v,
        vnom_eff,
        target_dc_kw,
        target_dc_ac,
        min_dc_ac_ratio,
        max_dc_ac_ratio,
        capacity_tolerance_pct,
        orientation_count,
    ))
}

/// Rayon-parallel full-catalog electrical sizing search across an arbitrary list of OND candidates.
///
/// Returns all feasible `(cand_idx, n_inv, n_ser, n_str, actual_dc_kw, actual_ac_kw, dc_ac, cap_err_pct, cost, max_str_per_mppt)`
/// sorted by ascending electrical cost (deterministic tie-break on `cand_idx`).
#[pyfunction]
#[pyo3(signature = (candidates, pnom_w, voc_cold, vmp_cold, vmp_hot, vmp_stc, vmax_std, imp_eff, isc_eff, target_dc_kw, target_dc_ac, min_dc_ac_ratio, max_dc_ac_ratio, capacity_tolerance_pct, orientation_count))]
pub fn search_catalog_inverter_sizing_rs(
    py: Python<'_>,
    candidates: Vec<OndBatchTuple>,
    pnom_w: f64,
    voc_cold: f64,
    vmp_cold: f64,
    vmp_hot: f64,
    vmp_stc: f64,
    vmax_std: f64,
    imp_eff: f64,
    isc_eff: f64,
    target_dc_kw: f64,
    target_dc_ac: f64,
    min_dc_ac_ratio: f64,
    max_dc_ac_ratio: f64,
    capacity_tolerance_pct: f64,
    orientation_count: usize,
) -> PyResult<Vec<SizingHit>> {
    if ![
        pnom_w,
        voc_cold,
        vmp_cold,
        vmp_hot,
        vmp_stc,
        vmax_std,
        imp_eff,
        isc_eff,
        target_dc_kw,
        target_dc_ac,
        min_dc_ac_ratio,
        max_dc_ac_ratio,
        capacity_tolerance_pct,
    ]
    .iter()
    .all(|v| v.is_finite())
        || target_dc_kw <= 0.0
        || pnom_w <= 0.0
        || imp_eff <= 0.0
        || isc_eff <= 0.0
    {
        return Err(PyValueError::new_err("Catalog sizing electrical parameters must be positive finite"));
    }

    let mut hits: Vec<SizingHit> = py.allow_threads(move || {
        let min_ac_needed = target_dc_kw * (1.0 - capacity_tolerance_pct / 100.0) / max_dc_ac_ratio;
        let max_ac_needed = target_dc_kw * (1.0 + capacity_tolerance_pct / 100.0) / min_dc_ac_ratio;
        let mid_dc_ac = 0.5 * (min_dc_ac_ratio + max_dc_ac_ratio);

        candidates
            .par_iter()
            .enumerate()
            .filter_map(|(idx, c)| {
                let (pnom_ac_kw, vmpp_min, vmpp_max, vabs_max, vnom_eff, nb_mppt, nb_inputs, idc_pm, isc_pm, idc_tot) = *c;
                if pnom_ac_kw <= 0.0 || nb_mppt == 0 || nb_inputs == 0 || nb_mppt < orientation_count {
                    return None;
                }
                let v_sys_max = vabs_max.min(vmax_std);
                let n_ser_max_voc = if voc_cold > 0.0 { (v_sys_max / voc_cold).floor() as isize } else { 0 };
                let n_ser_max_vmp = if vmp_cold > 0.0 { (vmpp_max / vmp_cold).floor() as isize } else { 0 };
                let n_ser_max = n_ser_max_voc.min(n_ser_max_vmp);
                let n_ser_min = if vmp_hot > 0.0 { (vmpp_min / vmp_hot).ceil() as isize } else { 9999 };
                if n_ser_max < 1 || n_ser_min > n_ser_max {
                    return None;
                }
                let max_str_imp = (idc_pm / imp_eff).floor() as usize;
                let max_str_isc = (isc_pm / isc_eff).floor() as usize;
                let max_str_pm = max_str_imp.min(max_str_isc);
                if max_str_pm < 1 {
                    return None;
                }
                let max_str_tot = match idc_tot {
                    Some(v) if v > 0.0 => (v / imp_eff).floor() as usize,
                    _ => nb_inputs,
                };
                let max_str_inv = nb_inputs.min(nb_mppt.saturating_mul(max_str_pm)).min(max_str_tot);
                if max_str_inv < orientation_count.max(1) {
                    return None;
                }
                let mut n_inv_min = ((min_ac_needed / pnom_ac_kw).floor() as isize).max(1) as usize;
                let mut n_inv_max = ((max_ac_needed / pnom_ac_kw).ceil() as isize).max(n_inv_min as isize) as usize;
                if n_inv_max - n_inv_min > 80 {
                    let center = ((target_dc_kw / mid_dc_ac) / pnom_ac_kw).round_ties_even().max(1.0) as usize;
                    n_inv_min = center.saturating_sub(20).max(1);
                    n_inv_max = center + 20;
                }
                let best = solve_single_ond_inner(
                    n_inv_min,
                    n_inv_max,
                    n_ser_min as usize,
                    n_ser_max as usize,
                    max_str_inv,
                    nb_mppt,
                    pnom_ac_kw,
                    pnom_w,
                    vmp_stc,
                    vnom_eff,
                    target_dc_kw,
                    target_dc_ac,
                    min_dc_ac_ratio,
                    max_dc_ac_ratio,
                    capacity_tolerance_pct,
                    orientation_count,
                )?;
                Some((idx, best.0, best.1, best.2, best.3, best.4, best.5, best.6, best.7, max_str_pm))
            })
            .collect()
    });
    hits.sort_by(|a, b| a.8.total_cmp(&b.8).then_with(|| a.0.cmp(&b.0)));
    Ok(hits)
}

#[inline]
fn write_col_letters(buf: &mut String, mut col_1based: usize) {
    let mut tmp = [0u8; 8];
    let mut len = 0usize;
    while col_1based > 0 {
        let rem = (col_1based - 1) % 26;
        tmp[len] = b'A' + (rem as u8);
        len += 1;
        col_1based = (col_1based - 1) / 26;
    }
    for i in (0..len).rev() {
        buf.push(tmp[i] as char);
    }
}

#[inline]
fn write_xml_escaped(buf: &mut String, s: &str) {
    for ch in s.chars() {
        match ch {
            '&' => buf.push_str("&amp;"),
            '<' => buf.push_str("&lt;"),
            '>' => buf.push_str("&gt;"),
            '"' => buf.push_str("&quot;"),
            '\'' => buf.push_str("&apos;"),
            // Strip illegal XML 1.0 control characters and non-characters U+FFFE/U+FFFF
            c if ((c as u32) < 0x20 && c != '\t' && c != '\n' && c != '\r')
                || c == '\u{FFFE}'
                || c == '\u{FFFF}' => {}
            c => buf.push(c),
        }
    }
}

/// Zero-crate pure-Rust OpenXML `<worksheet>` / `<sheetData>` streaming XML serializer.
///
/// Each cell tuple is `(kind: u8, num_val: f64, text_val: String, style_idx: u32)`:
/// - `kind == 0`: empty cell (skipped unless `style_idx > 0`)
/// - `kind == 1`: numeric value (`<v>...</v>`, finite check; non-finite becomes empty)
/// - `kind == 2`: inline string (`t="inlineStr"><is><t>...</t></is>`)
/// - `kind == 3`: Excel formula (`<f>...</f>` without leading `=`)
#[pyfunction]
#[pyo3(signature = (rows, col_widths=None, freeze_row=0, freeze_col=0))]
pub fn build_xlsx_sheet_xml_rs(
    py: Python<'_>,
    rows: Vec<Vec<(u8, f64, String, u32)>>,
    col_widths: Option<Vec<f64>>,
    freeze_row: usize,
    freeze_col: usize,
) -> PyResult<String> {
    let xml = py.allow_threads(move || {
        let est_cells: usize = rows.iter().map(|r| r.len()).sum();
        let mut buf = String::with_capacity(512 + est_cells.saturating_mul(42));
        buf.push_str(
            "<?xml version=\"1.0\" encoding=\"UTF-8\" standalone=\"yes\"?>\
             <worksheet xmlns=\"http://schemas.openxmlformats.org/spreadsheetml/2006/main\">",
        );
        if freeze_row > 0 || freeze_col > 0 {
            buf.push_str("<sheetViews><sheetView workbookViewId=\"0\"><pane");
            if freeze_col > 0 {
                let _ = write!(buf, " xSplit=\"{freeze_col}\"");
            }
            if freeze_row > 0 {
                let _ = write!(buf, " ySplit=\"{freeze_row}\"");
            }
            buf.push_str(" topLeftCell=\"");
            write_col_letters(&mut buf, freeze_col + 1);
            let _ = write!(
                buf,
                "{}\" activePane=\"bottomRight\" state=\"frozen\"/></sheetView></sheetViews>",
                freeze_row + 1
            );
        }
        if let Some(widths) = col_widths {
            if !widths.is_empty() {
                buf.push_str("<cols>");
                for (i, w) in widths.into_iter().enumerate() {
                    if w.is_finite() && w > 0.0 {
                        let c = i + 1;
                        let _ = write!(buf, "<col min=\"{c}\" max=\"{c}\" width=\"{w:.2}\" customWidth=\"1\"/>");
                    }
                }
                buf.push_str("</cols>");
            }
        }
        buf.push_str("<sheetData>");
        for (r_idx, row) in rows.iter().enumerate() {
            let r_num = r_idx + 1;
            let _ = write!(buf, "<row r=\"{r_num}\">");
            for (c_idx, (kind, num_v, txt_v, style_idx)) in row.iter().enumerate() {
                let k = *kind;
                let s_idx = *style_idx;
                if k == 0 && s_idx == 0 {
                    continue;
                }
                buf.push_str("<c r=\"");
                write_col_letters(&mut buf, c_idx + 1);
                let _ = write!(buf, "{r_num}\"");
                if s_idx > 0 {
                    let _ = write!(buf, " s=\"{s_idx}\"");
                }
                match k {
                    1 => {
                        if num_v.is_finite() {
                            let v = if num_v.abs() == 0.0 { 0.0 } else { *num_v };
                            let _ = write!(buf, "><v>{v}</v></c>");
                        } else {
                            buf.push_str("/>");
                        }
                    }
                    2 => {
                        buf.push_str(" t=\"inlineStr\"><is><t xml:space=\"preserve\">");
                        write_xml_escaped(&mut buf, txt_v);
                        buf.push_str("</t></is></c>");
                    }
                    3 => {
                        let f_clean = txt_v.strip_prefix('=').unwrap_or(txt_v.as_str());
                        buf.push_str("><f>");
                        write_xml_escaped(&mut buf, f_clean);
                        buf.push_str("</f></c>");
                    }
                    4 => {
                        let b_val = if *num_v != 0.0 { "1" } else { "0" };
                        let _ = write!(buf, " t=\"b\"><v>{b_val}</v></c>");
                    }
                    _ => {
                        buf.push_str("/>");
                    }
                }
            }
            buf.push_str("</row>");
        }
        buf.push_str("</sheetData></worksheet>");
        buf
    });
    Ok(xml)
}
