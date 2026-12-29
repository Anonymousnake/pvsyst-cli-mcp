use std::collections::HashMap;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyDict, PyList, PyString};
/// Exact Python `str.splitlines()` zero-allocation line iterator.
struct PyLines<'a> {
    s: &'a str,
    bytes: &'a [u8],
    pos: usize,
}

impl<'a> PyLines<'a> {
    #[inline]
    fn new(s: &'a str) -> Self {
        Self {
            s,
            bytes: s.as_bytes(),
            pos: 0,
        }
    }
}

impl<'a> Iterator for PyLines<'a> {
    type Item = &'a str;

    #[inline]
    fn next(&mut self) -> Option<&'a str> {
        let len = self.bytes.len();
        if self.pos >= len {
            return None;
        }
        let start = self.pos;
        let b = self.bytes;
        let mut i = start;
        while i < len {
            let c = b[i];
            if c == b'\n' {
                self.pos = i + 1;
                return Some(&self.s[start..i]);
            }
            if c == b'\r' {
                self.pos = if i + 1 < len && b[i + 1] == b'\n' {
                    i + 2
                } else {
                    i + 1
                };
                return Some(&self.s[start..i]);
            }
            if c <= 0x1E && matches!(c, 0x0B | 0x0C | 0x1C | 0x1D | 0x1E) {
                self.pos = i + 1;
                return Some(&self.s[start..i]);
            }
            if c == 0xC2 && i + 1 < len && b[i + 1] == 0x85 {
                self.pos = i + 2;
                return Some(&self.s[start..i]);
            }
            if c == 0xE2 && i + 2 < len && b[i + 1] == 0x80 && matches!(b[i + 2], 0xA8 | 0xA9) {
                self.pos = i + 3;
                return Some(&self.s[start..i]);
            }
            i += 1;
        }
        self.pos = len;
        Some(&self.s[start..len])
    }
}

#[inline]
fn is_ascii_ident_start(b: u8) -> bool {
    b.is_ascii_alphabetic() || b == b'_'
}

#[inline]
fn is_assignment_key_cont(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_' || b == b'#'
}

#[inline]
fn is_pv_word(s: &str) -> bool {
    let Some(rest) = s.strip_prefix("pv") else {
        return false;
    };
    !rest.is_empty() && rest.chars().all(|c| c.is_alphanumeric() || c == '_')
}

/// Match `^([ \t]*)([A-Za-z_][A-Za-z0-9_#]*)([ \t]*=[ \t]*)(.*?)([ \t]*)$` without regex.
#[inline]
fn parse_assignment(line: &str) -> Option<(&str, &str)> {
    let bytes = line.as_bytes();
    let len = bytes.len();
    let mut i = 0;
    while i < len && (bytes[i] == b' ' || bytes[i] == b'\t') {
        i += 1;
    }
    if i >= len || !is_ascii_ident_start(bytes[i]) {
        return None;
    }
    let key_start = i;
    i += 1;
    while i < len && is_assignment_key_cont(bytes[i]) {
        i += 1;
    }
    let key_end = i;
    while i < len && (bytes[i] == b' ' || bytes[i] == b'\t') {
        i += 1;
    }
    if i >= len || bytes[i] != b'=' {
        return None;
    }
    i += 1;
    while i < len && (bytes[i] == b' ' || bytes[i] == b'\t') {
        i += 1;
    }
    let val_start = i;
    let mut val_end = len;
    while val_end > val_start && (bytes[val_end - 1] == b' ' || bytes[val_end - 1] == b'\t') {
        val_end -= 1;
    }
    Some((&line[key_start..key_end], &line[val_start..val_end]))
}

#[inline]
fn object_close_alias(tag: &str) -> &str {
    match tag {
        "TAgeing" => "pvAgeing",
        "TOrientGroup" => "pvOrient",
        "TDomeOrientGroup" => "pvDomeOrient",
        "TSimulFich" => "pvSimulFile",
        other => other,
    }
}

/// Match `\s*End of (?:PVObject )?(pv\w+|TConverter|TCubicProfile|TAgeing|TOrientGroup|TDomeOrientGroup|TSimulFich)\s*`.
#[inline]
fn parse_object_close(trimmed: &str) -> Option<&str> {
    let rest = trimmed.strip_prefix("End of ")?;
    let kind = rest.strip_prefix("PVObject ").unwrap_or(rest);
    if is_pv_word(kind)
        || matches!(
            kind,
            "TConverter"
                | "TCubicProfile"
                | "TAgeing"
                | "TOrientGroup"
                | "TDomeOrientGroup"
                | "TSimulFich"
        )
    {
        Some(object_close_alias(kind))
    } else {
        None
    }
}

#[inline]
fn private_closer(owner: &str) -> Option<&'static str> {
    match owner {
        "TBatchSimul" | "TEnergyMixSet" | "TP50_P90" | "TPrintSettings" | "TWiringResistance" => {
            Some("EndTags")
        }
        "THouseHoldUses" => Some("End of HouseHoldUses"),
        "TWaterUse" => Some("End of WaterUse"),
        "TVarSimul" => Some("End of VarSimul="),
        "TEcoEvaluation" => Some("End of TEcoEvaluation"),
        "TFluide" => Some("End of TFluide"),
        "THistogramme" => Some("End of THistogramme"),
        "THourlyParams" => Some("End of THourlyParams"),
        "TInterpole2D" => Some("End of TInterpole2D"),
        "TParSimulSeries" => Some("End of TParSimulSeries"),
        "TPipe" => Some("End of TPipe"),
        _ => None,
    }
}

#[inline]
fn is_private_open(owner: &str, name: &str, value: &str) -> bool {
    match (owner, name, value) {
        ("pvProject", "PrintSettings", "TPrintSettings")
        | ("pvVCalcul", "BatchSimul", "TBatchSimul")
        | ("pvVCalcul", "EconomicEval", "TEcoEvaluation")
        | ("pvVCalcul", "P50_P90", "TP50_P90")
        | ("pvVCalcul", "Histogram", "THistogramme")
        | ("pvSimulPlot", "Histogram", "THistogramme")
        | ("pvCarbonBalance", "Custom_Fractions", "TEnergyMixSet")
        | ("pvCarbonBalance", "Custom_LCE_Definitions", "TEnergyMixSet")
        | ("pvSubArray", "WiringResistance", "TWiringResistance")
        | ("pvShdFTable", "SFTable", "TInterpole2D")
        | ("pvLoad", "HouseHoldUses", "THouseHoldUses")
        | ("pvLoad", "WaterUse", "TWaterUse")
        | ("pvLoad", "HourlyLoad", "THourlyParams")
        | ("pvHydrCircuit", "Fluide", "TFluide")
        | ("TEcoEvaluation", "HourlyTariff", "THourlyParams")
        | ("TEcoEvaluation", "HourlyCSVTariff", "TVarSimul")
        | ("TEcoEvaluation", "ConsumptionHourlyCSVTariff", "TVarSimul")
        | ("THourlyParams", "ParSimulH", "TVarSimul")
        | ("pvGridStorage", "ChargingPVFracParSim", "TParSimulSeries")
        | ("pvGridStorage", "ChargingPowerParSim", "TParSimulSeries")
        | ("pvGridStorage", "DischargingPowerParSim", "TParSimulSeries")
        | ("TParSimulSeries", "fVarSimul", "TVarSimul") => true,
        ("pvMeteoTransp", n, "TInterpole2D") => matches!(
            n,
            "TransposTable_Jan"
                | "TransposTable_Feb"
                | "TransposTable_Mar"
                | "TransposTable_Apr"
                | "TransposTable_May"
                | "TransposTable_Jun"
                | "TransposTable_Jul"
                | "TransposTable_Aug"
                | "TransposTable_Sep"
                | "TransposTable_Oct"
                | "TransposTable_Nov"
                | "TransposTable_Dec"
        ),
        _ => false,
    }
}

struct RawBlock {
    path: String,
    line: usize,
    object_type: String,
    end_line: usize,
    problems: Vec<String>,
    fields_order: Vec<String>,
    fields_map: HashMap<String, Vec<(usize, String)>>,
}

fn parse_pvobjects_inner(text: &str, include_private: bool) -> Result<Vec<RawBlock>, String> {
    let mut arena: Vec<RawBlock> = Vec::with_capacity(64);
    let mut result_indices: Vec<usize> = Vec::with_capacity(64);
    let mut stack: Vec<(String, usize)> = Vec::with_capacity(16);

    for (index, line) in PyLines::new(text).enumerate() {
        let owner_idx = stack.last().map(|&(_, idx)| idx);
        let owner_type: Option<&str> = owner_idx.map(|i| arena[i].object_type.as_str());
        let stripped = line.trim();

        if let Some(ow) = owner_type {
            if let Some(closer) = private_closer(ow) {
                if stripped == closer || (ow == "TVarSimul" && stripped.starts_with(closer)) {
                    let (_, popped) = stack.pop().unwrap();
                    arena[popped].end_line = index + 1;
                    continue;
                }
            }
        }

        if let Some(kind) = parse_object_close(stripped) {
            if owner_type != Some(kind) {
                return Err(format!("Unmatched object closing tag at line {}", index + 1));
            }
            let (_, popped) = stack.pop().unwrap();
            arena[popped].end_line = index + 1;
            continue;
        }

        let Some((name, raw_val)) = parse_assignment(line) else {
            continue;
        };

        let pipe = owner_type == Some("pvHydrCircuit")
            && name == "Pipe"
            && !raw_val.is_empty()
            && raw_val.chars().all(|c| c.is_ascii_digit());
        let private = pipe
            || (owner_type.is_some_and(|ow| is_private_open(ow, name, raw_val))
                && (raw_val != "TBatchSimul" || stack.len() == 1));
        let value = if pipe { "TPipe" } else { raw_val };
        let opens_object = (name.starts_with("PVObject_") && is_pv_word(value))
            || value == "TConverter"
            || value == "TCubicProfile";

        if owner_type == Some("TBatchSimul")
            && (opens_object || private || (name == "BatchSimul" && value == "TBatchSimul"))
        {
            return Err(format!("Unclosed BatchSimul before line {}", index + 1));
        }

        if opens_object || private {
            if stack.len() >= 64 {
                return Err("Object nesting exceeds 64 supported levels".to_string());
            }
            if let Some(top_idx) = owner_idx {
                if arena[top_idx].object_type == "TCubicProfile" {
                    arena[top_idx]
                        .problems
                        .push("Nested objects inside curves are unsupported".to_string());
                }
            }
            let path = if stack.is_empty() {
                String::new()
            } else {
                let mut p = String::new();
                for (seg, _) in &stack[1..] {
                    if !p.is_empty() {
                        p.push('/');
                    }
                    p.push_str(seg);
                }
                if !p.is_empty() {
                    p.push('/');
                }
                p.push_str(name);
                p
            };
            let new_idx = arena.len();
            arena.push(RawBlock {
                path,
                line: index + 1,
                object_type: value.to_string(),
                end_line: 0,
                problems: Vec::new(),
                fields_order: Vec::new(),
                fields_map: HashMap::new(),
            });
            if !private || include_private {
                result_indices.push(new_idx);
            }
            stack.push((name.to_string(), new_idx));
        } else if let Some(top_idx) = owner_idx {
            let blk = &mut arena[top_idx];
            if let Some(list) = blk.fields_map.get_mut(name) {
                list.push((index, value.to_string()));
            } else {
                let key = name.to_string();
                blk.fields_order.push(key.clone());
                blk.fields_map.insert(key, vec![(index, value.to_string())]);
            }
        }
    }

    if !stack.is_empty() {
        return Err("Unclosed component object".to_string());
    }

    // Extract requested blocks in original order
    let mut opt_arena: Vec<Option<RawBlock>> = arena.into_iter().map(Some).collect();
    let mut out = Vec::with_capacity(result_indices.len());
    for idx in result_indices {
        if let Some(blk) = opt_arena[idx].take() {
            out.push(blk);
        }
    }
    Ok(out)
}

/// Fast single-pass PVObject tree parser matching `pvobject.py:objects()`.
/// Returns list of `(path, line, object_type, end_line, problems, fields_dict)`.
#[pyfunction]
#[pyo3(signature = (text, include_private=false))]
pub fn parse_pvobjects_rs(
    py: Python<'_>,
    text: &str,
    include_private: bool,
) -> PyResult<Vec<(String, usize, String, usize, Vec<String>, Py<PyDict>)>> {
    let blocks = py
        .allow_threads(|| parse_pvobjects_inner(text, include_private))
        .map_err(PyValueError::new_err)?;

    let mut key_intern: HashMap<String, Py<PyString>> = HashMap::with_capacity(64);
    let mut out = Vec::with_capacity(blocks.len());
    for mut blk in blocks {
        let fdict = PyDict::new(py);
        for key in blk.fields_order {
            if let Some(vals) = blk.fields_map.remove(&key) {
                let py_key = if let Some(cached) = key_intern.get(&key) {
                    cached.bind(py)
                } else {
                    let s = PyString::new(py, &key);
                    key_intern.insert(key.clone(), s.unbind());
                    key_intern.get(&key).unwrap().bind(py)
                };
                fdict.set_item(py_key, vals)?;
            }
        }
        out.push((
            blk.path,
            blk.line,
            blk.object_type,
            blk.end_line,
            blk.problems,
            fdict.unbind(),
        ));
    }
    Ok(out)
}

// ============================================================================
// Streaming ASCII DXF Parser (exact match for dxf_import.py:_read_dxf_document)
// ============================================================================

#[inline]
fn parse_dxf_float(val: &str) -> Result<f64, String> {
    let s = val.trim();
    fast_float2::parse::<f64, _>(s)
        .or_else(|_| s.parse::<f64>())
        .ok()
        .filter(|number| number.is_finite())
        .ok_or_else(|| "Expected a finite DXF number".to_string())
}

#[inline]
fn parse_dxf_int(val: &str) -> Result<i64, String> {
    val.trim()
        .parse::<i64>()
        .map_err(|_| format!("invalid literal for int() with base 10: '{}'", val))
}

#[derive(Clone)]
struct DxfVertex {
    x: f64,
    y: f64,
    z: f64,
    bulge: f64,
    flag: i64,
    idx: Vec<i64>,
}

enum DxfEntity {
    LwPolyline {
        layer: String,
        closed: bool,
        z0: f64,
        thick: f64,
        pts: Vec<[f64; 3]>,
        cur_x: Option<f64>,
        cur_y: Option<f64>,
        cur_b: f64,
        nx: Option<f64>,
        ny: Option<f64>,
        nz: Option<f64>,
    },
    Polyline {
        layer: String,
        flag: i64,
        z0: f64,
        thick: f64,
        vertices: Vec<DxfVertex>,
        nx: Option<f64>,
        ny: Option<f64>,
        nz: Option<f64>,
    },
    Face3d {
        layer: String,
        coords: Vec<(i64, f64)>,
    },
    Point {
        layer: String,
        x: f64,
        y: f64,
        z: f64,
    },
    Circle {
        layer: String,
        cx: f64,
        cy: f64,
        cz: f64,
        r: f64,
        thick: f64,
        nx: Option<f64>,
        ny: Option<f64>,
        nz: Option<f64>,
    },
    Arc {
        layer: String,
        cx: f64,
        cy: f64,
        cz: f64,
        r: f64,
        start: f64,
        end: f64,
        thick: f64,
        nx: Option<f64>,
        ny: Option<f64>,
        nz: Option<f64>,
    },
    Ellipse {
        layer: String,
        cx: f64,
        cy: f64,
        cz: f64,
        mx: f64,
        my: f64,
        mz: f64,
        ratio: f64,
        start: f64,
        end: f64,
        nx: f64,
        ny: f64,
        nz: f64,
    },
    Line {
        layer: String,
        x1: f64,
        y1: f64,
        z1: f64,
        x2: f64,
        y2: f64,
        z2: f64,
    },
    Spline {
        layer: String,
        flag: i64,
        degree: i64,
        knots: Vec<f64>,
        weights: Vec<f64>,
        ctrl_pts: Vec<(f64, f64, f64)>,
        fit_pts: Vec<(f64, f64, f64)>,
        c_cur: [Option<f64>; 3],
        f_cur: [Option<f64>; 3],
    },
    Insert {
        layer: String,
        name: String,
        x: f64,
        y: f64,
        z: f64,
        sx: f64,
        sy: f64,
        sz: f64,
        rot: f64,
        cols: i64,
        rows: i64,
        col_sp: f64,
        row_sp: f64,
        nx: f64,
        ny: f64,
        nz: f64,
    },
}

struct DxfBlock {
    name: String,
    base: [f64; 3],
    entities: Vec<DxfEntity>,
}

fn new_dxf_entity(et: &str) -> Option<DxfEntity> {
    match et {
        "LWPOLYLINE" => Some(DxfEntity::LwPolyline {
            layer: "0".to_string(),
            closed: false,
            z0: 0.0,
            thick: 0.0,
            pts: Vec::new(),
            cur_x: None,
            cur_y: None,
            cur_b: 0.0,
            nx: None,
            ny: None,
            nz: None,
        }),
        "3DFACE" => Some(DxfEntity::Face3d {
            layer: "0".to_string(),
            coords: Vec::new(),
        }),
        "POINT" => Some(DxfEntity::Point {
            layer: "0".to_string(),
            x: 0.0,
            y: 0.0,
            z: 0.0,
        }),
        "CIRCLE" => Some(DxfEntity::Circle {
            layer: "0".to_string(),
            cx: 0.0,
            cy: 0.0,
            cz: 0.0,
            r: 0.0,
            thick: 0.0,
            nx: None,
            ny: None,
            nz: None,
        }),
        "ARC" => Some(DxfEntity::Arc {
            layer: "0".to_string(),
            cx: 0.0,
            cy: 0.0,
            cz: 0.0,
            r: 0.0,
            start: 0.0,
            end: 360.0,
            thick: 0.0,
            nx: None,
            ny: None,
            nz: None,
        }),
        "ELLIPSE" => Some(DxfEntity::Ellipse {
            layer: "0".to_string(),
            cx: 0.0,
            cy: 0.0,
            cz: 0.0,
            mx: 0.0,
            my: 0.0,
            mz: 0.0,
            ratio: 1.0,
            start: 0.0,
            end: 2.0 * std::f64::consts::PI,
            nx: 0.0,
            ny: 0.0,
            nz: 1.0,
        }),
        "LINE" => Some(DxfEntity::Line {
            layer: "0".to_string(),
            x1: 0.0,
            y1: 0.0,
            z1: 0.0,
            x2: 0.0,
            y2: 0.0,
            z2: 0.0,
        }),
        "SPLINE" => Some(DxfEntity::Spline {
            layer: "0".to_string(),
            flag: 0,
            degree: 3,
            knots: Vec::new(),
            weights: Vec::new(),
            ctrl_pts: Vec::new(),
            fit_pts: Vec::new(),
            c_cur: [None, None, None],
            f_cur: [None, None, None],
        }),
        "INSERT" => Some(DxfEntity::Insert {
            layer: "0".to_string(),
            name: String::new(),
            x: 0.0,
            y: 0.0,
            z: 0.0,
            sx: 1.0,
            sy: 1.0,
            sz: 1.0,
            rot: 0.0,
            cols: 1,
            rows: 1,
            col_sp: 0.0,
            row_sp: 0.0,
            nx: 0.0,
            ny: 0.0,
            nz: 1.0,
        }),
        _ => None,
    }
}

#[inline]
fn flush_spline_cur(cur: &mut [Option<f64>; 3], dst: &mut Vec<(f64, f64, f64)>) {
    if let (Some(x), Some(y)) = (cur[0], cur[1]) {
        dst.push((x, y, cur[2].unwrap_or(0.0)));
    }
    *cur = [None, None, None];
}

#[inline]
fn push_spline_coord(cur: &mut [Option<f64>; 3], dst: &mut Vec<(f64, f64, f64)>, slot: usize, val: f64) {
    if cur[slot].is_some() || (slot == 0 && cur[0].is_some() && cur[1].is_some()) {
        flush_spline_cur(cur, dst);
    }
    cur[slot] = Some(val);
    if cur[0].is_some() && cur[1].is_some() && cur[2].is_some() {
        flush_spline_cur(cur, dst);
    }
}

fn apply_dxf_code(ent: &mut DxfEntity, code: i64, val: &str) -> Result<(), String> {
    if code == 8 {
        let lay = if val.is_empty() { "0" } else { val };
        match ent {
            DxfEntity::LwPolyline { layer, .. }
            | DxfEntity::Polyline { layer, .. }
            | DxfEntity::Face3d { layer, .. }
            | DxfEntity::Point { layer, .. }
            | DxfEntity::Circle { layer, .. }
            | DxfEntity::Arc { layer, .. }
            | DxfEntity::Ellipse { layer, .. }
            | DxfEntity::Line { layer, .. }
            | DxfEntity::Spline { layer, .. }
            | DxfEntity::Insert { layer, .. } => {
                layer.clear();
                layer.push_str(lay);
            }
        }
        return Ok(());
    }
    match ent {
        DxfEntity::LwPolyline {
            closed,
            z0,
            thick,
            pts,
            cur_x,
            cur_y,
            cur_b,
            nx,
            ny,
            nz,
            ..
        } => match code {
            210 => *nx = Some(parse_dxf_float(val)?),
            220 => *ny = Some(parse_dxf_float(val)?),
            230 => *nz = Some(parse_dxf_float(val)?),
            70 => *closed = (parse_dxf_int(val)? & 1) != 0,
            38 => *z0 = parse_dxf_float(val)?,
            39 => *thick = parse_dxf_float(val)?,
            10 | 20 => {
                let fv = parse_dxf_float(val)?;
                let slot_filled = if code == 10 { cur_x.is_some() } else { cur_y.is_some() };
                if slot_filled && cur_x.is_some() && cur_y.is_some() {
                    pts.push([cur_x.unwrap(), cur_y.unwrap(), *cur_b]);
                    *cur_x = None;
                    *cur_y = None;
                    *cur_b = 0.0;
                }
                if code == 10 {
                    *cur_x = Some(fv);
                } else {
                    *cur_y = Some(fv);
                }
                if let (Some(x), Some(y)) = (*cur_x, *cur_y) {
                    pts.push([x, y, *cur_b]);
                    *cur_x = None;
                    *cur_y = None;
                    *cur_b = 0.0;
                }
            }
            42 => {
                let fv = parse_dxf_float(val)?;
                if cur_x.is_some() || cur_y.is_some() {
                    *cur_b = fv;
                } else if let Some(last) = pts.last_mut() {
                    last[2] = fv;
                }
            }
            _ => {}
        },
        DxfEntity::Polyline {
            flag,
            z0,
            thick,
            nx,
            ny,
            nz,
            ..
        } => match code {
            30 => *z0 = parse_dxf_float(val)?,
            39 => *thick = parse_dxf_float(val)?,
            210 => *nx = Some(parse_dxf_float(val)?),
            220 => *ny = Some(parse_dxf_float(val)?),
            230 => *nz = Some(parse_dxf_float(val)?),
            70 => *flag = parse_dxf_int(val)?,
            _ => {}
        },
        DxfEntity::Face3d { coords, .. } => {
            if matches!(code, 10..=13 | 20..=23 | 30..=33) {
                let fv = parse_dxf_float(val)?;
                if let Some(entry) = coords.iter_mut().find(|(k, _)| *k == code) {
                    entry.1 = fv;
                } else {
                    coords.push((code, fv));
                }
            }
        }
        DxfEntity::Point { x, y, z, .. } => match code {
            10 => *x = parse_dxf_float(val)?,
            20 => *y = parse_dxf_float(val)?,
            30 => *z = parse_dxf_float(val)?,
            _ => {}
        },
        DxfEntity::Circle {
            cx,
            cy,
            cz,
            r,
            thick,
            nx,
            ny,
            nz,
            ..
        } => match code {
            10 => *cx = parse_dxf_float(val)?,
            20 => *cy = parse_dxf_float(val)?,
            30 => *cz = parse_dxf_float(val)?,
            39 => *thick = parse_dxf_float(val)?,
            40 => *r = parse_dxf_float(val)?,
            210 => *nx = Some(parse_dxf_float(val)?),
            220 => *ny = Some(parse_dxf_float(val)?),
            230 => *nz = Some(parse_dxf_float(val)?),
            _ => {}
        },
        DxfEntity::Arc {
            cx,
            cy,
            cz,
            r,
            start,
            end,
            thick,
            nx,
            ny,
            nz,
            ..
        } => match code {
            10 => *cx = parse_dxf_float(val)?,
            20 => *cy = parse_dxf_float(val)?,
            30 => *cz = parse_dxf_float(val)?,
            39 => *thick = parse_dxf_float(val)?,
            40 => *r = parse_dxf_float(val)?,
            50 => *start = parse_dxf_float(val)?,
            51 => *end = parse_dxf_float(val)?,
            210 => *nx = Some(parse_dxf_float(val)?),
            220 => *ny = Some(parse_dxf_float(val)?),
            230 => *nz = Some(parse_dxf_float(val)?),
            _ => {}
        },
        DxfEntity::Ellipse {
            cx,
            cy,
            cz,
            mx,
            my,
            mz,
            ratio,
            start,
            end,
            nx,
            ny,
            nz,
            ..
        } => match code {
            10 => *cx = parse_dxf_float(val)?,
            20 => *cy = parse_dxf_float(val)?,
            30 => *cz = parse_dxf_float(val)?,
            11 => *mx = parse_dxf_float(val)?,
            21 => *my = parse_dxf_float(val)?,
            31 => *mz = parse_dxf_float(val)?,
            40 => *ratio = parse_dxf_float(val)?,
            41 => *start = parse_dxf_float(val)?,
            42 => *end = parse_dxf_float(val)?,
            210 => *nx = parse_dxf_float(val)?,
            220 => *ny = parse_dxf_float(val)?,
            230 => *nz = parse_dxf_float(val)?,
            _ => {}
        },
        DxfEntity::Line {
            x1,
            y1,
            z1,
            x2,
            y2,
            z2,
            ..
        } => match code {
            10 => *x1 = parse_dxf_float(val)?,
            20 => *y1 = parse_dxf_float(val)?,
            30 => *z1 = parse_dxf_float(val)?,
            11 => *x2 = parse_dxf_float(val)?,
            21 => *y2 = parse_dxf_float(val)?,
            31 => *z2 = parse_dxf_float(val)?,
            _ => {}
        },
        DxfEntity::Spline {
            flag,
            degree,
            knots,
            weights,
            ctrl_pts,
            fit_pts,
            c_cur,
            f_cur,
            ..
        } => match code {
            70 => *flag = parse_dxf_int(val)?,
            71 => *degree = parse_dxf_int(val)?,
            40 => knots.push(parse_dxf_float(val)?),
            41 => weights.push(parse_dxf_float(val)?),
            10 => push_spline_coord(c_cur, ctrl_pts, 0, parse_dxf_float(val)?),
            20 => push_spline_coord(c_cur, ctrl_pts, 1, parse_dxf_float(val)?),
            30 => push_spline_coord(c_cur, ctrl_pts, 2, parse_dxf_float(val)?),
            11 => {
                flush_spline_cur(c_cur, ctrl_pts);
                push_spline_coord(f_cur, fit_pts, 0, parse_dxf_float(val)?);
            }
            21 => {
                flush_spline_cur(c_cur, ctrl_pts);
                push_spline_coord(f_cur, fit_pts, 1, parse_dxf_float(val)?);
            }
            31 => {
                flush_spline_cur(c_cur, ctrl_pts);
                push_spline_coord(f_cur, fit_pts, 2, parse_dxf_float(val)?);
            }
            _ => {}
        },
        DxfEntity::Insert {
            name,
            x,
            y,
            z,
            sx,
            sy,
            sz,
            rot,
            cols,
            rows,
            col_sp,
            row_sp,
            nx,
            ny,
            nz,
            ..
        } => match code {
            2 => {
                name.clear();
                name.push_str(val);
            }
            10 => *x = parse_dxf_float(val)?,
            20 => *y = parse_dxf_float(val)?,
            30 => *z = parse_dxf_float(val)?,
            41 => *sx = parse_dxf_float(val)?,
            42 => *sy = parse_dxf_float(val)?,
            43 => *sz = parse_dxf_float(val)?,
            50 => *rot = parse_dxf_float(val)?,
            44 => *col_sp = parse_dxf_float(val)?,
            45 => *row_sp = parse_dxf_float(val)?,
            210 => *nx = parse_dxf_float(val)?,
            220 => *ny = parse_dxf_float(val)?,
            230 => *nz = parse_dxf_float(val)?,
            70 | 71 => {
                let cnt = parse_dxf_int(val)?;
                if cnt < 0 {
                    return Err("DXF INSERT rows/cols cannot be negative".to_string());
                }
                if code == 70 {
                    *cols = cnt.max(1);
                } else {
                    *rows = cnt.max(1);
                }
            }
            _ => {}
        },
    }
    Ok(())
}

fn apply_vertex_code(v: &mut DxfVertex, code: i64, val: &str) -> Result<(), String> {
    match code {
        10 => v.x = parse_dxf_float(val)?,
        20 => v.y = parse_dxf_float(val)?,
        30 => v.z = parse_dxf_float(val)?,
        42 => v.bulge = parse_dxf_float(val)?,
        70 => v.flag = parse_dxf_int(val)?,
        71 | 72 | 73 | 74 => v.idx.push(parse_dxf_int(val)?),
        _ => {}
    }
    Ok(())
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum DxfSection {
    None,
    Header,
    Blocks,
    Entities,
    Other,
}

fn parse_dxf_document_inner<'a>(text: &'a str) -> Result<(i64, Vec<DxfBlock>, Vec<DxfEntity>), String> {
    let mut lines = PyLines::new(text);
    let mut line_idx: usize = 0;

    let mut insunits_code: i64 = 6;
    let mut section = DxfSection::None;
    let mut in_insunits = false;

    let mut entity: Option<DxfEntity> = None;
    let mut active_poly: Option<DxfEntity> = None;
    let mut editing_vertex = false;
    let mut editing_poly_header = false;

    let mut current_block: Option<DxfBlock> = None;
    let mut in_block_hdr = false;

    let mut blocks: Vec<DxfBlock> = Vec::new();
    let mut entities: Vec<DxfEntity> = Vec::new();

    let flush_entity = |entity: &mut Option<DxfEntity>,
                        active_poly: &Option<DxfEntity>,
                        section: DxfSection,
                        current_block: &mut Option<DxfBlock>,
                        entities: &mut Vec<DxfEntity>| {
        if let Some(mut e) = entity.take() {
            if active_poly.is_none() {
                if let DxfEntity::Spline {
                    c_cur,
                    f_cur,
                    ctrl_pts,
                    fit_pts,
                    ..
                } = &mut e
                {
                    flush_spline_cur(c_cur, ctrl_pts);
                    flush_spline_cur(f_cur, fit_pts);
                }
                if section == DxfSection::Blocks {
                    if let Some(blk) = current_block.as_mut() {
                        blk.entities.push(e);
                        return;
                    }
                }
                entities.push(e);
            }
        }
    };

    let push_poly = |poly: DxfEntity,
                     section: DxfSection,
                     current_block: &mut Option<DxfBlock>,
                     entities: &mut Vec<DxfEntity>| {
        if section == DxfSection::Blocks {
            if let Some(blk) = current_block.as_mut() {
                blk.entities.push(poly);
                return;
            }
        }
        entities.push(poly);
    };

    let mut pending_pair: Option<(i64, &str)> = None;

    let next_pair = |lines: &mut PyLines<'a>,
                     line_idx: &mut usize,
                     pending: &mut Option<(i64, &'a str)>|
     -> Result<Option<(i64, &'a str)>, String> {
        if let Some(p) = pending.take() {
            return Ok(Some(p));
        }
        let Some(code_line) = lines.next() else {
            return Ok(None);
        };
        let Some(val_line) = lines.next() else {
            return Ok(None);
        };
        let cur_line_1 = *line_idx + 1;
        *line_idx += 2;
        let code = code_line.trim().parse::<i64>().map_err(|_| {
            format!("Invalid DXF group code at line {}: {:?}", cur_line_1, code_line)
        })?;
        Ok(Some((code, val_line.trim())))
    };

    while let Some((code, val)) = next_pair(&mut lines, &mut line_idx, &mut pending_pair)? {
        if code == 0 && val.eq_ignore_ascii_case("SECTION") {
            if let Some((c2, v2)) = next_pair(&mut lines, &mut line_idx, &mut pending_pair)? {
                if c2 == 2 {
                    section = if v2.eq_ignore_ascii_case("HEADER") {
                        DxfSection::Header
                    } else if v2.eq_ignore_ascii_case("BLOCKS") {
                        DxfSection::Blocks
                    } else if v2.eq_ignore_ascii_case("ENTITIES") {
                        DxfSection::Entities
                    } else {
                        DxfSection::Other
                    };
                } else {
                    pending_pair = Some((c2, v2));
                }
            }
            continue;
        }
        if code == 0 && val.eq_ignore_ascii_case("ENDSEC") {
            flush_entity(&mut entity, &active_poly, section, &mut current_block, &mut entities);
            if let Some(poly) = active_poly.take() {
                push_poly(poly, section, &mut current_block, &mut entities);
            }
            editing_vertex = false;
            editing_poly_header = false;
            section = DxfSection::None;
            in_insunits = false;
            current_block = None;
            in_block_hdr = false;
            continue;
        }
        if section == DxfSection::Header {
            if code == 9 {
                in_insunits = val.eq_ignore_ascii_case("$INSUNITS");
            } else if in_insunits && code == 70 {
                insunits_code = parse_dxf_int(val)?;
                in_insunits = false;
            }
            continue;
        }
        if section != DxfSection::Blocks && section != DxfSection::Entities {
            continue;
        }
        if code == 0 {
            flush_entity(&mut entity, &active_poly, section, &mut current_block, &mut entities);
            editing_vertex = false;
            editing_poly_header = false;
            let et = val.to_ascii_uppercase();
            if section == DxfSection::Blocks {
                if et == "BLOCK" {
                    active_poly = None;
                    current_block = Some(DxfBlock {
                        name: String::new(),
                        base: [0.0, 0.0, 0.0],
                        entities: Vec::new(),
                    });
                    in_block_hdr = true;
                    continue;
                }
                if et == "ENDBLK" {
                    if let Some(poly) = active_poly.take() {
                        if let Some(blk) = current_block.as_mut() {
                            blk.entities.push(poly);
                        }
                    }
                    if let Some(blk) = current_block.take() {
                        if !blk.name.is_empty() {
                            blocks.push(blk);
                        }
                    }
                    in_block_hdr = false;
                    continue;
                }
                if current_block.is_none() {
                    continue;
                }
                in_block_hdr = false;
            }
            if et == "VERTEX" {
                if let Some(DxfEntity::Polyline { z0, vertices, .. }) = active_poly.as_mut() {
                    vertices.push(DxfVertex {
                        x: 0.0,
                        y: 0.0,
                        z: *z0,
                        bulge: 0.0,
                        flag: 0,
                        idx: Vec::new(),
                    });
                    editing_vertex = true;
                }
            } else if et == "SEQEND" {
                if let Some(poly) = active_poly.take() {
                    push_poly(poly, section, &mut current_block, &mut entities);
                }
            } else if et == "POLYLINE" {
                active_poly = Some(DxfEntity::Polyline {
                    layer: "0".to_string(),
                    flag: 0,
                    z0: 0.0,
                    thick: 0.0,
                    vertices: Vec::new(),
                    nx: None,
                    ny: None,
                    nz: None,
                });
                editing_poly_header = true;
            } else {
                entity = new_dxf_entity(&et);
            }
            continue;
        }
        if section == DxfSection::Blocks && in_block_hdr {
            if let Some(blk) = current_block.as_mut() {
                if code == 2 || (code == 3 && blk.name.is_empty()) {
                    blk.name = val.to_string();
                } else if code == 10 {
                    blk.base[0] = parse_dxf_float(val)?;
                } else if code == 20 {
                    blk.base[1] = parse_dxf_float(val)?;
                } else if code == 30 {
                    blk.base[2] = parse_dxf_float(val)?;
                }
            }
            continue;
        }
        if editing_vertex {
            if let Some(DxfEntity::Polyline { vertices, .. }) = active_poly.as_mut() {
                if let Some(v) = vertices.last_mut() {
                    apply_vertex_code(v, code, val)?;
                }
            }
        } else if let Some(ref mut e) = entity {
            apply_dxf_code(e, code, val)?;
        } else if editing_poly_header {
            if let Some(ref mut p) = active_poly {
                apply_dxf_code(p, code, val)?;
            }
        }
    }

    flush_entity(&mut entity, &active_poly, section, &mut current_block, &mut entities);
    Ok((insunits_code, blocks, entities))
}

fn entity_to_pydict<'py>(py: Python<'py>, ent: DxfEntity) -> PyResult<Bound<'py, PyDict>> {
    let d = PyDict::new(py);
    match ent {
        DxfEntity::LwPolyline {
            layer,
            closed,
            z0,
            thick,
            pts,
            nx,
            ny,
            nz,
            ..
        } => {
            d.set_item("type", "LWPOLYLINE")?;
            d.set_item("layer", layer)?;
            d.set_item("closed", closed)?;
            d.set_item("z0", z0)?;
            d.set_item("thick", thick)?;
            let pts_list = PyList::empty(py);
            for p in pts {
                pts_list.append(vec![p[0], p[1], p[2]])?;
            }
            d.set_item("pts", pts_list)?;
            if let Some(v) = nx { d.set_item("nx", v)?; }
            if let Some(v) = ny { d.set_item("ny", v)?; }
            if let Some(v) = nz { d.set_item("nz", v)?; }
        }
        DxfEntity::Polyline {
            layer,
            flag,
            z0,
            thick,
            vertices,
            nx,
            ny,
            nz,
        } => {
            d.set_item("type", "POLYLINE")?;
            d.set_item("layer", layer)?;
            d.set_item("flag", flag)?;
            d.set_item("z0", z0)?;
            d.set_item("thick", thick)?;
            let vlist = PyList::empty(py);
            for v in vertices {
                let vd = PyDict::new(py);
                vd.set_item("type", "VERTEX")?;
                vd.set_item("x", v.x)?;
                vd.set_item("y", v.y)?;
                vd.set_item("z", v.z)?;
                vd.set_item("bulge", v.bulge)?;
                vd.set_item("flag", v.flag)?;
                vd.set_item("idx", v.idx)?;
                vlist.append(vd)?;
            }
            d.set_item("vertices", vlist)?;
            if let Some(v) = nx { d.set_item("nx", v)?; }
            if let Some(v) = ny { d.set_item("ny", v)?; }
            if let Some(v) = nz { d.set_item("nz", v)?; }
        }
        DxfEntity::Face3d { layer, coords } => {
            d.set_item("type", "3DFACE")?;
            d.set_item("layer", layer)?;
            let cd = PyDict::new(py);
            for (k, v) in coords {
                cd.set_item(k, v)?;
            }
            d.set_item("coords", cd)?;
        }
        DxfEntity::Point { layer, x, y, z } => {
            d.set_item("type", "POINT")?;
            d.set_item("layer", layer)?;
            d.set_item("x", x)?;
            d.set_item("y", y)?;
            d.set_item("z", z)?;
        }
        DxfEntity::Circle {
            layer,
            cx,
            cy,
            cz,
            r,
            thick,
            nx,
            ny,
            nz,
        } => {
            d.set_item("type", "CIRCLE")?;
            d.set_item("layer", layer)?;
            d.set_item("cx", cx)?;
            d.set_item("cy", cy)?;
            d.set_item("cz", cz)?;
            d.set_item("r", r)?;
            d.set_item("thick", thick)?;
            if let Some(v) = nx { d.set_item("nx", v)?; }
            if let Some(v) = ny { d.set_item("ny", v)?; }
            if let Some(v) = nz { d.set_item("nz", v)?; }
        }
        DxfEntity::Arc {
            layer,
            cx,
            cy,
            cz,
            r,
            start,
            end,
            thick,
            nx,
            ny,
            nz,
        } => {
            d.set_item("type", "ARC")?;
            d.set_item("layer", layer)?;
            d.set_item("cx", cx)?;
            d.set_item("cy", cy)?;
            d.set_item("cz", cz)?;
            d.set_item("r", r)?;
            d.set_item("start", start)?;
            d.set_item("end", end)?;
            d.set_item("thick", thick)?;
            if let Some(v) = nx { d.set_item("nx", v)?; }
            if let Some(v) = ny { d.set_item("ny", v)?; }
            if let Some(v) = nz { d.set_item("nz", v)?; }
        }
        DxfEntity::Ellipse {
            layer,
            cx,
            cy,
            cz,
            mx,
            my,
            mz,
            ratio,
            start,
            end,
            nx,
            ny,
            nz,
        } => {
            d.set_item("type", "ELLIPSE")?;
            d.set_item("layer", layer)?;
            d.set_item("cx", cx)?;
            d.set_item("cy", cy)?;
            d.set_item("cz", cz)?;
            d.set_item("mx", mx)?;
            d.set_item("my", my)?;
            d.set_item("mz", mz)?;
            d.set_item("ratio", ratio)?;
            d.set_item("start", start)?;
            d.set_item("end", end)?;
            d.set_item("nx", nx)?;
            d.set_item("ny", ny)?;
            d.set_item("nz", nz)?;
        }
        DxfEntity::Line {
            layer,
            x1,
            y1,
            z1,
            x2,
            y2,
            z2,
        } => {
            d.set_item("type", "LINE")?;
            d.set_item("layer", layer)?;
            d.set_item("x1", x1)?;
            d.set_item("y1", y1)?;
            d.set_item("z1", z1)?;
            d.set_item("x2", x2)?;
            d.set_item("y2", y2)?;
            d.set_item("z2", z2)?;
        }
        DxfEntity::Spline {
            layer,
            flag,
            degree,
            knots,
            weights,
            ctrl_pts,
            fit_pts,
            ..
        } => {
            d.set_item("type", "SPLINE")?;
            d.set_item("layer", layer)?;
            d.set_item("flag", flag)?;
            d.set_item("degree", degree)?;
            d.set_item("knots", knots)?;
            d.set_item("weights", weights)?;
            d.set_item("ctrl_pts", ctrl_pts)?;
            d.set_item("fit_pts", fit_pts)?;
        }
        DxfEntity::Insert {
            layer,
            name,
            x,
            y,
            z,
            sx,
            sy,
            sz,
            rot,
            cols,
            rows,
            col_sp,
            row_sp,
            nx,
            ny,
            nz,
        } => {
            d.set_item("type", "INSERT")?;
            d.set_item("layer", layer)?;
            d.set_item("name", name)?;
            d.set_item("x", x)?;
            d.set_item("y", y)?;
            d.set_item("z", z)?;
            d.set_item("sx", sx)?;
            d.set_item("sy", sy)?;
            d.set_item("sz", sz)?;
            d.set_item("rot", rot)?;
            d.set_item("cols", cols)?;
            d.set_item("rows", rows)?;
            d.set_item("col_sp", col_sp)?;
            d.set_item("row_sp", row_sp)?;
            d.set_item("nx", nx)?;
            d.set_item("ny", ny)?;
            d.set_item("nz", nz)?;
        }
    }
    Ok(d)
}

/// Fast single-pass streaming ASCII DXF parser matching `dxf_import.py:_read_dxf_document(_dxf_pairs(text))`.
#[pyfunction]
pub fn parse_dxf_document_rs(
    py: Python<'_>,
    text: &str,
) -> PyResult<(i64, Py<PyDict>, Py<PyList>)> {
    let (insunits_code, blocks, entities) = py
        .allow_threads(|| parse_dxf_document_inner(text))
        .map_err(PyValueError::new_err)?;

    let py_blocks = PyDict::new(py);
    for blk in blocks {
        let key_py = PyString::new(py, &blk.name).call_method0("casefold")?;
        let bd = PyDict::new(py);
        bd.set_item("name", blk.name)?;
        bd.set_item("base", vec![blk.base[0], blk.base[1], blk.base[2]])?;
        let elist = PyList::empty(py);
        for e in blk.entities {
            elist.append(entity_to_pydict(py, e)?)?;
        }
        bd.set_item("entities", elist)?;
        py_blocks.set_item(key_py, bd)?;
    }

    let py_entities = PyList::empty(py);
    for e in entities {
        py_entities.append(entity_to_pydict(py, e)?)?;
    }

    Ok((insunits_code, py_blocks.unbind(), py_entities.unbind()))
}
