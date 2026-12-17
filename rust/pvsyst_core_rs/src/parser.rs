//! Zero-copy streaming parsers for PVsyst PVObject files, ASCII DXF documents,
//! and rayon-parallel ComposPV component library metadata scanning.

use std::collections::HashMap;
use std::fs;
use std::path::Path;

use pyo3::exceptions::PyValueError;
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyDict, PyFloat, PyInt, PyList, PyString};
use rayon::prelude::*;

const MAX_COMP_BYTES: usize = 2_000_000;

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
fn is_ascii_ident_cont(b: u8) -> bool {
    b.is_ascii_alphanumeric() || b == b'_'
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

/// Match `^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$` without regex.
#[inline]
fn parse_field(line: &str) -> Option<(&str, &str)> {
    let trimmed = line.trim();
    let eq = trimmed.find('=')?;
    let key = trimmed[..eq].trim_end();
    let kb = key.as_bytes();
    if kb.is_empty() || !is_ascii_ident_start(kb[0]) || !kb[1..].iter().all(|&b| is_ascii_ident_cont(b)) {
        return None;
    }
    let val = trimmed[eq + 1..].trim_start();
    Some((key, val))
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
        .map_err(|_| format!("could not convert string to float: '{}'", val))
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

// ============================================================================
// Rayon-Parallel ComposPV Component Library Metadata Scanner
// ============================================================================

enum SpecVal {
    Float(f64),
    Int(i64),
    Bool(bool),
    Str(String),
}

struct ScannedEntry {
    format: String,
    manufacturer: Option<String>,
    model: Option<String>,
    specs: Vec<(&'static str, SpecVal)>,
}

#[inline]
fn round_n(v: f64, decimals: i32) -> f64 {
    let factor = 10_f64.powi(decimals);
    (v * factor).round_ties_even() / factor
}

#[inline]
fn parse_finite_float_first(vals: Option<&Vec<String>>) -> Option<f64> {
    let s = vals?.first()?.trim();
    let v = fast_float2::parse::<f64, _>(s).or_else(|_| s.parse::<f64>()).ok()?;
    if v.is_finite() { Some(v) } else { None }
}

#[inline]
fn parse_hex_flags(raw: &str) -> Option<u32> {
    let hex = raw.strip_prefix('$')?;
    if hex.is_empty() || hex.len() > 8 || !hex.bytes().all(|b| b.is_ascii_hexdigit()) {
        return None;
    }
    u32::from_str_radix(hex, 16).ok()
}

fn check_structural_clean(kind: &str, root_type: &str, text: &str, fields: &HashMap<String, Vec<String>>) -> bool {
    let mut first_line: Option<&str> = None;
    let mut last_line: Option<&str> = None;
    let mut stack: Vec<&str> = Vec::with_capacity(8);

    for raw in PyLines::new(text) {
        let line = raw.trim();
        if line.is_empty() {
            continue;
        }
        if first_line.is_none() {
            first_line = Some(line);
        }
        last_line = Some(line);

        if let Some((k, v)) = parse_field(line) {
            if k.starts_with("PVObject_") && is_pv_word(v) {
                stack.push(v);
                continue;
            }
            if v == "TConverter" || v == "TCubicProfile" {
                stack.push(v);
                continue;
            }
        }
        if let Some(rest) = line.strip_prefix("End of ") {
            let tag = rest.strip_prefix("PVObject ").unwrap_or(rest);
            let is_inspect_close = (tag.starts_with("pv")
                && tag.len() > 2
                && tag.as_bytes()[2..].iter().all(|&b| is_ascii_ident_cont(b)))
                || matches!(tag, "TConverter" | "TCubicProfile" | "TAgeing");
            if is_inspect_close {
                let closed = object_close_alias(tag);
                let expected = match stack.pop() {
                    Some(top) => top,
                    None => return false,
                };
                if expected != closed {
                    return false;
                }
            }
        }
    }

    let expected_hdr = format!("PVObject_={}", root_type);
    let expected_ftr = format!("End of PVObject {}", root_type);
    if first_line != Some(expected_hdr.as_str()) || last_line != Some(expected_ftr.as_str()) || !stack.is_empty() {
        return false;
    }
    if kind != "REV" {
        match fields.get("PVObject_Commercial") {
            Some(v) if v.len() == 1 && v[0] == "pvCommercial" => {}
            _ => return false,
        }
    }
    if kind == "OND" {
        let ok_conv = matches!(fields.get("Converter"), Some(v) if v.len() == 1 && v[0] == "TConverter");
        let ok_prof = matches!(fields.get("ProfilPIO"), Some(v) if v.len() == 1 && v[0] == "TCubicProfile");
        if !ok_conv || !ok_prof {
            return false;
        }
    }
    true
}

fn add_pan_voltages(specs: &mut Vec<(&'static str, SpecVal)>, iec: Option<f64>, ul: Option<f64>) {
    if let Some(v) = iec {
        specs.push(("v_max_iec", SpecVal::Float(v)));
    }
    if let Some(v) = ul {
        specs.push(("v_max_ul", SpecVal::Float(v)));
    }
    if let Some(v) = iec.into_iter().chain(ul).reduce(f64::max) {
        specs.push(("vmax_v", SpecVal::Float(v)));
        specs.push(("max_system_voltage_v", SpecVal::Float(v)));
    }
}

#[test]
fn pan_voltage_ratings_are_independent() {
    let mut specs = Vec::new();
    add_pan_voltages(&mut specs, Some(1500.0), Some(1000.0));
    let ratings: Vec<_> = specs.iter().filter_map(|(key, spec)| match spec {
        SpecVal::Float(v) => Some((*key, *v)),
        _ => None,
    }).collect();
    assert_eq!(ratings, vec![("v_max_iec", 1500.0), ("v_max_ul", 1000.0),
                            ("vmax_v", 1500.0), ("max_system_voltage_v", 1500.0)]);
}

fn scan_one_component(kind: &str, root_type: &str, path_str: &str) -> Option<ScannedEntry> {
    let path = Path::new(path_str);
    let meta = fs::symlink_metadata(path).ok()?;
    if meta.file_type().is_symlink() || !meta.is_file() || meta.len() as usize > MAX_COMP_BYTES {
        return None;
    }
    let data = fs::read(path).ok()?;
    if data.len() > MAX_COMP_BYTES {
        return None;
    }

    if kind == "PAN" && data.starts_with(b"pvModule;") {
        return Some(ScannedEntry {
            format: "legacy-binary".to_string(),
            manufacturer: None,
            model: None,
            specs: Vec::new(),
        });
    }

    let raw_str = std::str::from_utf8(&data).ok()?;
    let text = raw_str.strip_prefix('\u{FEFF}').unwrap_or(raw_str);
    let expected_prefix = format!("PVObject_={}", root_type);
    if text.contains('\0') || !text.starts_with(&expected_prefix) {
        return None;
    }

    // Extract flat fields matching ComponentStore._fields()
    let mut fields: HashMap<String, Vec<String>> = HashMap::with_capacity(32);
    for line in PyLines::new(text) {
        if let Some((k, v)) = parse_field(line) {
            fields
                .entry(k.to_string())
                .or_default()
                .push(v.to_string());
        }
    }

    // Resolve manufacturer & model matching _inspect() -> pan_validation_fields / _owned_identity
    let mut manufacturer = fields.get("Manufacturer").and_then(|v| v.first()).cloned();
    let mut model = fields.get("Model").and_then(|v| v.first()).cloned();

    if check_structural_clean(kind, root_type, text, &fields) {
        if let Ok(blocks) = parse_pvobjects_inner(text, false) {
            if kind == "PAN" {
                let roots: Vec<&RawBlock> = blocks.iter().filter(|b| b.path.is_empty()).collect();
                let comms: Vec<&RawBlock> = blocks.iter().filter(|b| b.path == "PVObject_Commercial").collect();
                if roots.len() == 1
                    && roots[0].object_type == "pvModule"
                    && comms.len() == 1
                    && comms[0].object_type == "pvCommercial"
                {
                    manufacturer = comms[0]
                        .fields_map
                        .get("Manufacturer")
                        .and_then(|v| v.first())
                        .map(|(_, s)| s.clone());
                    model = comms[0]
                        .fields_map
                        .get("Model")
                        .and_then(|v| v.first())
                        .map(|(_, s)| s.clone());
                }
            } else {
                let find_owned = |key: &str| -> Option<String> {
                    for b in blocks.iter().filter(|b| b.path == "PVObject_Commercial") {
                        if let Some(vals) = b.fields_map.get(key) {
                            return vals.first().map(|(_, s)| s.clone());
                        }
                    }
                    for b in blocks.iter().filter(|b| b.path.is_empty()) {
                        if let Some(vals) = b.fields_map.get(key) {
                            return vals.first().map(|(_, s)| s.clone());
                        }
                    }
                    None
                };
                manufacturer = find_owned("Manufacturer");
                model = find_owned("Model");
            }
        }
    }

    // Extract electrical specs matching _extract_specs()
    let mut specs: Vec<(&'static str, SpecVal)> = Vec::with_capacity(12);
    match kind {
        "PAN" => {
            let mut bifi_factor: Option<f64> = None;
            for (raw_k, out_k) in [
                ("PNom", "pnom_w"),
                ("Voc", "voc_v"),
                ("Vmp", "vmp_v"),
                ("Imp", "imp_a"),
                ("BifacialityFactor", "bifaciality_factor"),
            ] {
                if let Some(v) = parse_finite_float_first(fields.get(raw_k)) {
                    if out_k == "bifaciality_factor" {
                        bifi_factor = Some(v);
                    }
                    specs.push((out_k, SpecVal::Float(v)));
                }
            }
            if let Some(isc) = parse_finite_float_first(fields.get("ISC").or_else(|| fields.get("Isc"))) {
                specs.push(("isc_a", SpecVal::Float(isc)));
            }
            let flags_raw = fields.get("Flags").and_then(|v| v.first()).map(|s| s.as_str()).unwrap_or("");
            let flag_bifi = parse_hex_flags(flags_raw).is_some_and(|f| (f & 0x0080_0000) != 0);
            let is_bifi = flag_bifi || bifi_factor.is_some_and(|bf| bf > 0.0);
            specs.push(("bifacial", SpecVal::Bool(is_bifi)));
            let v_iec = parse_finite_float_first(fields.get("VMaxIEC"));
            let v_ul = parse_finite_float_first(fields.get("VMaxUL"));
            add_pan_voltages(&mut specs, v_iec, v_ul);
        }
        "OND" => {
            let mut pnom_ac: Option<f64> = None;
            for (raw_k, out_k) in [
                ("PNomConv", "pnom_ac_kw"),
                ("PMaxOUT", "pmax_ac_kw"),
                ("VMppMin", "vmpp_min_v"),
                ("VMPPMax", "vmpp_max_v"),
                ("VAbsMax", "vabs_max_v"),
                ("EfficMax", "effic_max_pct"),
            ] {
                if let Some(v) = parse_finite_float_first(fields.get(raw_k)) {
                    if out_k == "pnom_ac_kw" {
                        pnom_ac = Some(v);
                    }
                    specs.push((out_k, SpecVal::Float(v)));
                }
            }
            if let Some(kw) = pnom_ac {
                specs.push(("pnom_w", SpecVal::Float(round_n(kw * 1000.0, 2))));
            }
            if let Some(mppt) = parse_finite_float_first(fields.get("NbMPPT")) {
                specs.push(("nb_mppt", SpecVal::Int(mppt as i64)));
            }
        }
        "BTR" => {
            // Exact match for builtin_btr.py:parse_btr_electrical
            let mut btr_fields: HashMap<&str, &str> = HashMap::with_capacity(32);
            for line in PyLines::new(text) {
                let trimmed = line.trim();
                if let Some(eq) = trimmed.find('=') {
                    let key = trimmed[..eq].trim_end();
                    if !key.is_empty() && key.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
                        let val = trimmed[eq + 1..].trim_start();
                        btr_fields.entry(key).or_insert(val);
                    }
                }
            }
            let pf = |k: &str| -> Option<f64> {
                let s = btr_fields.get(k)?.trim();
                let v = fast_float2::parse::<f64, _>(s).or_else(|_| s.parse::<f64>()).ok()?;
                if v.is_finite() { Some(v) } else { None }
            };
            let v_cell = pf("VNomCell");
            let n_cs = pf("NCellSerie");
            let n_cp = pf("NCellParall");
            let n_bs = pf("NBlockSerie");
            let n_bp = pf("NBlockParall");
            let cap = match btr_fields.get("CapNomC10").copied() {
                Some(s) if !s.is_empty() => pf("CapNomC10"),
                _ => pf("CapaRef"),
            };
            let i_ch = pf("IMaxCharge");
            let i_dis = pf("IMaxDischarge");

            let to_pos_i64 = |opt: Option<f64>| -> Option<i64> {
                let v = opt?;
                if v >= 1.0 && v <= 1_000_000_000_000.0 { Some(v as i64) } else { None }
            };
            let n_cs_i = to_pos_i64(n_cs);
            let n_cp_i = to_pos_i64(n_cp).unwrap_or(1);
            let n_bs_i = to_pos_i64(n_bs).unwrap_or(1);
            let n_bp_i = to_pos_i64(n_bp).unwrap_or(1);

            let v_nom = match (v_cell, n_cs_i) {
                (Some(vc), Some(ncs)) if vc > 0.0 => Some(round_n(vc * (ncs as f64) * (n_bs_i as f64), 3)),
                _ => None,
            };
            let energy_kwh = match (v_nom, cap) {
                (Some(vn), Some(c)) if c > 0.0 => Some(round_n((vn * c * (n_bp_i as f64)) / 1000.0, 3)),
                _ => None,
            };
            let max_ch_kw = match (v_nom, i_ch) {
                (Some(vn), Some(ic)) if ic > 0.0 => Some(round_n(1.01 * vn * ic * (n_bp_i as f64) / 1000.0, 4)),
                _ => None,
            };
            let max_dis_kw = match (v_nom, i_dis) {
                (Some(vn), Some(id)) if id > 0.0 => Some(round_n(1.00 * vn * id * (n_bp_i as f64) / 1000.0, 4)),
                _ => None,
            };

            if let Some(&bt) = btr_fields.get("BattTechnol") {
                if !bt.is_empty() {
                    specs.push(("batt_technol", SpecVal::Str(bt.to_string())));
                }
            }
            if let Some(c) = cap { specs.push(("cap_nom_ah", SpecVal::Float(c))); }
            if let Some(vc) = v_cell { specs.push(("v_nom_cell", SpecVal::Float(vc))); }
            if let Some(ncs) = n_cs_i {
                specs.push(("n_cell_serie", SpecVal::Int(ncs)));
                specs.push(("n_block_serie", SpecVal::Int(n_bs_i)));
                if let Some(tot) = ncs.checked_mul(n_bs_i) {
                    specs.push(("n_cells_s_total", SpecVal::Int(tot)));
                }
            }
            specs.push(("n_cell_parall", SpecVal::Int(n_cp_i)));
            specs.push(("n_block_parall", SpecVal::Int(n_bp_i)));
            if let Some(vn) = v_nom {
                specs.push(("v_nom_v", SpecVal::Float(vn)));
                specs.push(("module_voltage_v", SpecVal::Float(vn)));
            }
            if let Some(ek) = energy_kwh {
                specs.push(("energy_kwh", SpecVal::Float(ek)));
                specs.push(("nominal_energy_kwh", SpecVal::Float(ek)));
                let dod = match (pf("SOCLD"), pf("SOCLG")) {
                    (Some(lo), Some(hi)) if (0.0..=1.0).contains(&lo) && hi > lo && hi <= 1.0 => hi - lo,
                    _ => {
                        let is_li = btr_fields
                            .get("BattTechnol")
                            .map(|s| s.to_ascii_lowercase().contains("li"))
                            .unwrap_or(false);
                        if is_li { 0.85 } else { 0.50 }
                    }
                };
                specs.push(("usable_energy_kwh", SpecVal::Float(round_n(ek * dod, 3))));
            }
            if let Some(ic) = i_ch { specs.push(("i_max_charge_a", SpecVal::Float(ic))); }
            if let Some(id) = i_dis { specs.push(("i_max_discharge_a", SpecVal::Float(id))); }
            if let Some(mc) = max_ch_kw { specs.push(("max_charge_kw_per_module", SpecVal::Float(mc))); }
            if let Some(md) = max_dis_kw { specs.push(("max_discharge_kw_per_module", SpecVal::Float(md))); }
            specs.push(("power_limit_verified", SpecVal::Bool(max_ch_kw.is_some() || max_dis_kw.is_some())));
        }
        "GEN" => {
            if let Some(pgen) = parse_finite_float_first(fields.get("PNomGen")) {
                specs.push(("pnom_gen_kva", SpecVal::Float(pgen)));
                specs.push(("pnom_w", SpecVal::Float(round_n(pgen * 1000.0, 2))));
            }
        }
        _ => {}
    }

    Some(ScannedEntry {
        format: "text".to_string(),
        manufacturer,
        model,
        specs,
    })
}

/// Rayon-parallel bulk metadata scanner for ComposPV/ component files.
/// Returns `Vec<Option<(format, manufacturer, model, specs_dict)>>` aligned 1:1 with `file_paths`.
#[pyfunction]
pub fn scan_components_dir_rs(
    py: Python<'_>,
    kind: &str,
    root_type: &str,
    file_paths: Vec<String>,
) -> PyResult<Vec<Option<(String, Option<String>, Option<String>, Py<PyDict>)>>> {
    let kind_owned = kind.to_string();
    let root_owned = root_type.to_string();

    let scanned: Vec<Option<ScannedEntry>> = py.allow_threads(|| {
        file_paths
            .par_iter()
            .map(|p| scan_one_component(&kind_owned, &root_owned, p))
            .collect()
    });

    let mut out = Vec::with_capacity(scanned.len());
    for item in scanned {
        match item {
            None => out.push(None),
            Some(entry) => {
                let sdict = PyDict::new(py);
                for (k, v) in entry.specs {
                    match v {
                        SpecVal::Float(f) => sdict.set_item(k, PyFloat::new(py, f))?,
                        SpecVal::Int(i) => sdict.set_item(k, PyInt::new(py, i))?,
                        SpecVal::Bool(b) => sdict.set_item(k, PyBool::new(py, b))?,
                        SpecVal::Str(s) => sdict.set_item(k, s)?,
                    }
                }
                out.push(Some((
                    entry.format,
                    entry.manufacturer,
                    entry.model,
                    sdict.unbind(),
                )));
            }
        }
    }
    Ok(out)
}
