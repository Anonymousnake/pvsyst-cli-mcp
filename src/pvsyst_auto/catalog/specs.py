"""Tiered datasheet field definitions, bilingual missing-field questions, and unit normalization."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from pvsyst_auto.components.single_diode import _VALID_TECHNOLS as VALID_TECHNOLS

CATALOG_TYPES = ("PAN", "OND", "BESS")
VALID_COUPLING_TYPES = ("ac_cabinet", "dc_hybrid", "central_container")
VALID_CHEMISTRIES = ("LFP", "NMC")


@dataclass(frozen=True)
class FieldSpec:
    key: str
    tier: int  # 1 = hard required (block & ask), 3 = confirmable optional (never silent default)
    canonical_unit: str
    allowed_units: tuple[str, ...]
    question_zh: str
    question_en: str
    example: str
    value_kind: str = "float"  # "float" | "int" | "str" | "bool"
    default_value: Any = None
    default_note: str = ""


PAN_SPECS: tuple[FieldSpec, ...] = (
    FieldSpec("pnom_w", 1, "W", ("W", "Wp", "kW"), "组件标称功率 Pnom（STC，单位 W）是多少？",
              "What is the module nominal STC power Pnom (W)?", "585 W"),
    FieldSpec("voc_v", 1, "V", ("V",), "组件开路电压 Voc（STC，单位 V）是多少？",
              "What is the open-circuit voltage Voc (V) at STC?", "51.6 V"),
    FieldSpec("isc_a", 1, "A", ("A",), "组件短路电流 Isc（STC，单位 A）是多少？",
              "What is the short-circuit current Isc (A) at STC?", "14.32 A"),
    FieldSpec("vmp_v", 1, "V", ("V",), "组件最大功率点电压 Vmp（STC，单位 V）是多少？",
              "What is the maximum power point voltage Vmp (V) at STC?", "43.3 V"),
    FieldSpec("imp_a", 1, "A", ("A",), "组件最大功率点电流 Imp（STC，单位 A）是多少？",
              "What is the maximum power point current Imp (A) at STC?", "13.51 A"),
    FieldSpec("width_m", 1, "m", ("m", "mm"), "组件宽度（短边，单位 mm 或 m）是多少？",
              "What is the module width (mm or m)?", "1134 mm"),
    FieldSpec("height_m", 1, "m", ("m", "mm"), "组件长度（长边，单位 mm 或 m）是多少？",
              "What is the module length/height (mm or m)?", "2278 mm"),
    FieldSpec("n_cells_s", 1, "count", ("count", "cells"),
              "组件单支路串联电池片数 NCelS 是多少？（如 144 片半片通常为 NCelS=72、NCelP=2）",
              "What is the number of series-connected cells NCelS? (e.g. 144 half-cut = NCelS 72, NCelP 2)",
              "72", value_kind="int"),
    FieldSpec("n_cells_p", 1, "count", ("count", "strings"),
              "组件内部并联电池串数 NCelP 是多少？（常规半片组件为 2，整片为 1）",
              "What is the number of internal parallel cell strings NCelP? (2 for half-cut, 1 for full-cell)",
              "2", value_kind="int"),
    FieldSpec("mu_voc_mv_per_c", 1, "mV/degC", ("mV/degC", "mV/C", "V/degC", "V/C", "V_per_degC", "%/degC", "%/C", "pct_per_degC"),
              "组件开路电压温度系数 β_Voc 是多少？（如 -0.25 %/°C 或 -129 mV/°C，注意带负号）",
              "What is the Voc temperature coefficient (e.g. -0.25 %/degC or -129 mV/degC)?", "-0.25 %/degC"),
    FieldSpec("mu_pmp_pct_per_c", 1, "%/degC", ("%/degC", "%/C", "pct_per_degC"),
              "组件峰值功率温度系数 γ_Pmp 是多少？（如 -0.30 %/°C，注意带负号）",
              "What is the Pmax temperature coefficient (%/degC, negative)?", "-0.30 %/degC"),
    FieldSpec("mu_isc_ma_per_c", 1, "mA/degC", ("mA/degC", "mA/C", "A/degC", "A/C", "A_per_degC", "%/degC", "%/C", "pct_per_degC"),
              "组件短路电流温度系数 α_Isc 是多少？（如 +0.045 %/°C 或 +6.4 mA/°C）",
              "What is the Isc temperature coefficient (e.g. +0.045 %/degC or +6.4 mA/degC)?", "+0.045 %/degC"),
    FieldSpec("vmax_iec_v", 1, "V", ("V",), "组件最大系统电压 VMaxIEC 是多少？（如 1500 V 或 1000 V）",
              "What is the maximum IEC system voltage VMaxIEC (e.g. 1500 V or 1000 V)?", "1500 V"),
    FieldSpec("is_bifacial", 3, "bool", ("bool",), "该组件是否为双面组件？（true / false）",
              "Is this module bifacial (true / false)?", "false",
              value_kind="bool", default_value=False, default_note="Assumed monofacial when bifacial status is not declared"),
    FieldSpec("depth_m", 3, "m", ("m", "mm"), "组件边框厚度（mm 或 m）是多少？",
              "What is the module frame thickness/depth (mm or m)?", "30 mm",
              default_value=0.030, default_note="Standard 30 mm anodized aluminum frame"),
    FieldSpec("weight_kg", 3, "kg", ("kg",), "单块组件重量（kg）是多少？",
              "What is the single-module weight (kg)?", "32.0 kg",
              default_value=28.0, default_note="Typical utility glass-module weight"),
    FieldSpec("n_diode", 3, "count", ("count",), "接线盒旁路二极管数量是多少？（常规 3 个）",
              "How many bypass diodes are in the junction box (typically 3)?", "3",
              value_kind="int", default_value=3, default_note="Standard 3 bypass diodes"),
    FieldSpec("vmax_ul_v", 3, "V", ("V",), "组件 UL 最大系统电压 VMaxUL 是多少？（若无 UL 认证可确认模型占位值与 VMaxIEC 相同）",
              "What is VMaxUL (V)? (If no UL listing, confirm model placeholder mirroring VMaxIEC)", "1500 V",
              default_value=None, default_note="Model placeholder mirroring VMaxIEC (not a sourced UL certification)"),
    FieldSpec("technol", 3, "enum", ("enum",),
              f"电池技术类型是什么？（PVsyst 支持枚举: {' / '.join(VALID_TECHNOLS)}，单晶 TOPCon/HJT 选 mtSiMono）",
              f"What is the PVsyst cell technology ({', '.join(VALID_TECHNOLS)}; mono TOPCon/HJT uses mtSiMono)?",
              "mtSiMono", value_kind="str", default_value="mtSiMono", default_note="PVsyst crystalline mono-Si default"),
)

OND_SPECS: tuple[FieldSpec, ...] = (
    FieldSpec("pnom_ac_kw", 1, "kW", ("kW", "W", "MW"), "逆变器额定交流输出有功功率 Pnom_AC（kW）是多少？",
              "What is the inverter nominal AC active power Pnom_AC (kW)?", "100 kW"),
    FieldSpec("pmax_ac_kw", 1, "kW", ("kW", "W", "MW"),
              "逆变器最大交流输出有功功率 Pmax_AC（kW）是多少？（若手册仅标 kVA，请乘以对应功率因数换算为 kW）",
              "What is the inverter maximum AC active power Pmax_AC (kW)? (Do not pass kVA without power factor)", "110 kW"),
    FieldSpec("vout_ac_v", 1, "V", ("V",), "逆变器额定并网交流电压（V）是多少？（如 230V / 400V / 800V）",
              "What is the nominal AC grid voltage VOutConv (e.g. 230 V, 400 V, 800 V)?", "400 V"),
    FieldSpec("phases", 1, "count", ("count",), "逆变器是单相还是三相？（1 = 单相，3 = 三相）",
              "Is the inverter single-phase (1) or three-phase (3)?", "3", value_kind="int"),
    FieldSpec("vmpp_min_v", 1, "V", ("V",), "MPPT 最低工作电压 VMppMin（V）是多少？",
              "What is the minimum MPPT operating voltage VMppMin (V)?", "200 V"),
    FieldSpec("vmpp_max_v", 1, "V", ("V",), "MPPT 最高工作电压 VMppMax（V）是多少？",
              "What is the maximum MPPT operating voltage VMppMax (V)?", "1000 V"),
    FieldSpec("vabs_max_v", 1, "V", ("V",), "最大直流输入开路耐压 VAbsMax（V）是多少？（如 1100V / 1500V）",
              "What is the absolute maximum DC input voltage VAbsMax (e.g. 1100 V / 1500 V)?", "1100 V"),
    FieldSpec("nb_mppt", 1, "count", ("count",), "逆变器独立 MPPT 路数是多少？",
              "How many independent MPPT trackers does the inverter have?", "9", value_kind="int"),
    FieldSpec("nb_inputs", 1, "count", ("count",), "逆变器直流组串总输入端子数是多少？",
              "What is the total number of DC string inputs?", "18", value_kind="int"),
    FieldSpec("idc_max_a", 1, "A", ("A",),
              "逆变器最大直流输入电流是多少？（可提供总电流 idc_max_a 或单路 MPPT 电流 idc_max_per_mppt_a）",
              "What is the maximum DC input current (total idc_max_a or per-MPPT idc_max_per_mppt_a, A)?", "270 A"),
    FieldSpec("effic_max_pct", 1, "%", ("%", "ratio"), "逆变器最高效率 EfficMax（%）是多少？",
              "What is the inverter maximum efficiency EfficMax (%)?", "98.7 %"),
    FieldSpec("effic_euro_pct", 1, "%", ("%", "ratio"), "逆变器欧洲效率 EfficEuro（或 CEC 效率，%）是多少？",
              "What is the European (or CEC) weighted efficiency EfficEuro (%)?", "98.3 %"),
    FieldSpec("p_seuil_w", 3, "W", ("W", "kW"), "逆变器最小启动/阈值功率 PSeuil（W）是多少？",
              "What is the inverter start/threshold power PSeuil (W)?", "500 W",
              default_value=None, default_note="Estimated as max(5 W, 0.5% of Pnom_AC)"),
    FieldSpec("night_loss_w", 3, "W", ("W", "kW"), "逆变器夜间自耗电 Night_Loss（W）是多少？",
              "What is the inverter night standby consumption Night_Loss (W)?", "10 W",
              default_value=None, default_note="Estimated as max(1 W, 0.01% of Pnom_AC)"),
    FieldSpec("isc_max_per_mppt_a", 3, "A", ("A",), "单路 MPPT 最大短路电流限值 Isc_max（A）是多少？",
              "What is the maximum short-circuit current per MPPT Isc_max (A)?", "40 A",
              default_value=None, default_note="Estimated as 1.25 * per-MPPT max operating current"),
    FieldSpec("width_m", 3, "m", ("m", "mm"), "逆变器外形宽度（mm 或 m）是多少？",
              "What is the inverter width (mm or m)?", "1050 mm",
              default_value=0.70, default_note="Generic cabinet width"),
    FieldSpec("height_m", 3, "m", ("m", "mm"), "逆变器外形高度（mm 或 m）是多少？",
              "What is the inverter height (mm or m)?", "660 mm",
              default_value=0.65, default_note="Generic cabinet height"),
    FieldSpec("depth_m", 3, "m", ("m", "mm"), "逆变器外形深度（mm 或 m）是多少？",
              "What is the inverter depth (mm or m)?", "360 mm",
              default_value=0.35, default_note="Generic cabinet depth"),
    FieldSpec("weight_kg", 3, "kg", ("kg",), "逆变器整机重量（kg）是多少？",
              "What is the inverter weight (kg)?", "87 kg",
              default_value=75.0, default_note="Generic inverter weight"),
)

BESS_SPECS: tuple[FieldSpec, ...] = (
    FieldSpec("coupling_type", 1, "enum", ("enum",),
              "储能拓扑类型是什么？（ac_cabinet 工商业交流一体柜 / dc_hybrid 光储直流一体机 / central_container 大型集装箱）",
              "What is the BESS coupling architecture (ac_cabinet / dc_hybrid / central_container)?",
              "ac_cabinet", value_kind="str"),
    FieldSpec("chemistry", 1, "enum", ("enum",), "电芯化学体系是什么？（LFP 磷酸铁锂 / NMC 三元）",
              "What is the battery cell chemistry (LFP / NMC)?", "LFP", value_kind="str"),
    FieldSpec("rated_energy_kwh", 1, "kWh", ("kWh", "MWh", "Wh"), "储能系统额定能量容量（kWh）是多少？",
              "What is the BESS rated energy capacity (kWh)?", "215 kWh"),
    FieldSpec("rated_power_kw", 1, "kW", ("kW", "MW", "W"), "储能系统额定充放电功率（kW）是多少？",
              "What is the BESS rated active power (kW)?", "100 kW"),
    FieldSpec("nominal_voltage_v", 1, "V", ("V",), "电池簇/电池包额定直流电压（V）是多少？",
              "What is the battery pack/rack nominal DC voltage (V)?", "768 V"),
    FieldSpec("round_trip_efficiency_pct", 1, "%", ("%", "ratio"),
              "储能往返效率 RTE（%）是多少？（交流整柜请填交流侧 RTE，如 88%）",
              "What is the BESS round-trip efficiency RTE (%)? (AC-side RTE for cabinets/containers)", "88.0 %"),
    FieldSpec("dod_max_pct", 1, "%", ("%", "ratio"), "最大允许放电深度 DoD（%）是多少？（如 90%）",
              "What is the maximum allowed depth of discharge DoD (%)?", "90.0 %"),
    FieldSpec("cycle_life_80dod", 1, "cycles", ("cycles", "count"),
              "额定循环寿命（次，通常对应 80%–90% DoD 至 EOL）是多少？",
              "What is the rated cycle life (cycles to EOL)?", "6000", value_kind="int"),
    FieldSpec("n_cells_s", 3, "count", ("count", "cells"),
              "电池簇/包内电芯串联数 NCellSerie 是多少？（未给可按标称电压/单体电压 3.2V 推算）",
              "What is the number of series cells NCellSerie? (Can derive from nominal_voltage_v / V_cell)",
              "240", value_kind="int", default_value=None, default_note="Derived from nominal_voltage_v / cell nominal V"),
    FieldSpec("n_cells_p", 3, "count", ("count", "strings"),
              "电池簇/包内电芯并联支路数 NCellParall 是多少？（默认 1）",
              "What is the number of parallel cell strings NCellParall?", "1",
              value_kind="int", default_value=1, default_note="Single parallel string per module/rack"),
    FieldSpec("max_charge_current_a", 3, "A", ("A",),
              "电池直流侧最大充电电流 IMaxCharge（A）是多少？",
              "What is the battery DC-side maximum charge current IMaxCharge (A)?", "130 A",
              default_value=None, default_note="Estimated as rated_power_kw * 1000 / nominal_voltage_v"),
    FieldSpec("max_discharge_current_a", 3, "A", ("A",),
              "电池直流侧最大放电电流 IMaxDischarge（A）是多少？",
              "What is the battery DC-side maximum discharge current IMaxDischarge (A)?", "130 A",
              default_value=None, default_note="Estimated as rated_power_kw * 1000 / nominal_voltage_v"),
    FieldSpec("aux_power_kw", 3, "kW", ("kW", "W"),
              "储能系统温控空调/液冷+BMS 辅助用电平均功率（kW）是多少？",
              "What is the average auxiliary power consumption (HVAC/liquid cooling + BMS, kW)?", "1.5 kW",
              default_value=None, default_note="Estimated as 1.5% of rated_power_kw (cabinet/container) or 0.05 kW (dc_hybrid)"),
    FieldSpec("internal_resistance_mohm", 3, "mOhm", ("mOhm", "Ohm"),
              "单体等效内阻（mOhm）是多少？",
              "What is the per-cell internal resistance (mOhm)?", "0.5 mOhm",
              default_value=None, default_note="Chemistry-typical LFP/NMC per-string I10 voltage drop model"),
    FieldSpec("coulombic_efficiency", 3, "ratio", ("ratio", "%"),
              "电芯直流库仑效率 EfficI（0.88–0.99）是多少？",
              "What is the cell DC coulombic efficiency EfficI (0.88–0.99)?", "0.97",
              default_value=None, default_note="Chemistry default (0.97 LFP / 0.96 NMC)"),
    FieldSpec("soh_eol", 3, "ratio", ("ratio", "%"),
              "质保寿命终止容量保持率 SOH_EOL（如 0.80 或 80%）是多少？",
              "What is the end-of-life state of health SOH_EOL (e.g. 0.80 or 80%)?", "0.80",
              default_value=0.80, default_note="Industry standard 80% SOH end-of-life"),
    FieldSpec("lifetime_years_20c", 3, "years", ("years", "yr"),
              "20–25°C 下设计日历寿命（年）是多少？",
              "What is the calendar lifetime at 20-25 degC (years)?", "15",
              default_value=None, default_note="Chemistry default (15 yr LFP / 12 yr NMC)"),
    FieldSpec("width_m", 3, "m", ("m", "mm"), "储能柜/电池包宽度（mm 或 m）是多少？",
              "What is the BESS cabinet/pack width (mm or m)?", "1300 mm",
              default_value=1.0, default_note="Generic cabinet width"),
    FieldSpec("height_m", 3, "m", ("m", "mm"), "储能柜/电池包高度（mm 或 m）是多少？",
              "What is the BESS cabinet/pack height (mm or m)?", "2350 mm",
              default_value=2.0, default_note="Generic cabinet height"),
    FieldSpec("depth_m", 3, "m", ("m", "mm"), "储能柜/电池包深度（mm 或 m）是多少？",
              "What is the BESS cabinet/pack depth (mm or m)?", "1300 mm",
              default_value=1.0, default_note="Generic cabinet depth"),
    FieldSpec("weight_kg", 3, "kg", ("kg",), "储能柜/电池包总重量（kg）是多少？",
              "What is the BESS cabinet/pack weight (kg)?", "2400 kg",
              default_value=2200.0, default_note="Generic cabinet weight"),
)

FIELD_SPECS: dict[str, dict[str, FieldSpec]] = {
    "PAN": {s.key: s for s in PAN_SPECS},
    "OND": {s.key: s for s in OND_SPECS},
    "BESS": {s.key: s for s in BESS_SPECS},
}

# Optional / conditional extra fields with explicit (canonical_unit, allowed_units) contracts.
EXTRA_FIELD_UNITS: dict[str, dict[str, tuple[str, tuple[str, ...]]]] = {
    "PAN": {
        "bifaciality_factor": ("ratio", ("ratio", "%")),
    },
    "OND": {
        "idc_max_per_mppt_a": ("A", ("A",)),
        "vnom_dc_v": ("V", ("V",)),
        "effic_cec_pct": ("%", ("%", "ratio")),
        "v_nom_eff_1": ("V", ("V",)),
        "v_nom_eff_2": ("V", ("V",)),
        "v_nom_eff_3": ("V", ("V",)),
        "effic_max_v_1": ("%", ("%", "ratio")),
        "effic_max_v_2": ("%", ("%", "ratio")),
        "effic_max_v_3": ("%", ("%", "ratio")),
        "effic_euro_v_1": ("%", ("%", "ratio")),
        "effic_euro_v_2": ("%", ("%", "ratio")),
        "effic_euro_v_3": ("%", ("%", "ratio")),
        "three_voltage_voltages": ("list", ()),
        "three_voltage_effic_max": ("list", ()),
        "three_voltage_effic_euro": ("list", ()),
        "three_voltage_curves": ("dict", ()),
    },
    "BESS": {
        "ac_voltage_v": ("V", ("V",)),
        "capacity_ah": ("Ah", ("Ah",)),
        "usable_energy_kwh": ("kWh", ("kWh", "MWh", "Wh")),
        "pcs_efficiency_pct": ("%", ("%", "ratio")),
    },
}

EXTRA_ALLOWED_KEYS: dict[str, set[str]] = {k: set(v) for k, v in EXTRA_FIELD_UNITS.items()}

LEGACY_TO_CATALOG_KEY: dict[str, dict[str, str]] = {
    "PAN": {
        "PNom": "pnom_w", "Voc": "voc_v", "ISC": "isc_a", "Vmp": "vmp_v", "Imp": "imp_a",
        "Width": "width_m", "Height": "height_m", "Depth": "depth_m", "Weight": "weight_kg",
        "NCelS": "n_cells_s", "NCelP": "n_cells_p", "NDiode": "n_diode",
        "MuISC": "mu_isc_ma_per_c", "muVocSpec": "mu_voc_mv_per_c", "muPmpReq": "mu_pmp_pct_per_c",
        "BifacialityFactor": "bifaciality_factor", "VMaxIEC": "vmax_iec_v", "VMaxUL": "vmax_ul_v",
    },
    "OND": {
        "PNomConv": "pnom_ac_kw", "PMaxOUT": "pmax_ac_kw", "VOutConv": "vout_ac_v",
        "VMppMin": "vmpp_min_v", "VMPPMax": "vmpp_max_v", "VAbsMax": "vabs_max_v",
        "EfficMax": "effic_max_pct", "EfficEuro": "effic_euro_pct",
        "NbMPPT": "nb_mppt", "NbInputs": "nb_inputs", "IDCMax": "idc_max_a",
        "VNomEff1": "v_nom_eff_1", "VNomEff2": "v_nom_eff_2", "VNomEff3": "v_nom_eff_3",
        "EfficMaxV1": "effic_max_v_1", "EfficMaxV2": "effic_max_v_2", "EfficMaxV3": "effic_max_v_3",
        "EfficEuroV1": "effic_euro_v_1", "EfficEuroV2": "effic_euro_v_2", "EfficEuroV3": "effic_euro_v_3",
        "Width": "width_m", "Height": "height_m", "Depth": "depth_m", "Weight": "weight_kg",
    },
    "BESS": {
        "CapNomC10": "capacity_ah", "EnergyKWh": "rated_energy_kwh", "VNom": "nominal_voltage_v",
        "NCellSerie": "n_cells_s", "NCellParall": "n_cells_p", "ResInterne": "internal_resistance_mohm",
        "EfficI": "coulombic_efficiency", "IMaxCharge": "max_charge_current_a",
        "IMaxDischarge": "max_discharge_current_a", "CycleLife80DOD": "cycle_life_80dod",
        "SOHEOL": "soh_eol", "DureeVie20": "lifetime_years_20c",
        "Width": "width_m", "Height": "height_m", "Depth": "depth_m", "Weight": "weight_kg",
    },
}


def _finite_number(val: Any, key: str, errors: list[dict[str, Any]]) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        errors.append({"field": key, "code": "invalid_number", "message": f"{key} must be a finite number, got {val!r}"})
        return None
    try:
        num = float(val)
    except OverflowError:
        errors.append({"field": key, "code": "numeric_overflow", "message": f"{key} overflows IEEE-754 float"})
        return None
    if not math.isfinite(num):
        errors.append({"field": key, "code": "non_finite", "message": f"{key} must be finite, got {val!r}"})
        return None
    return num


def _convert_unit(
    key: str,
    raw_val: float,
    unit: str | None,
    *,
    canonical_unit: str,
    allowed_units: tuple[str, ...],
    context_vals: dict[str, Any],
    conversions: list[dict[str, Any]],
    errors: list[dict[str, Any]],
) -> float | None:
    u = canonical_unit if unit is None else unit.strip()
    if allowed_units and u not in allowed_units:
        hint = " (convert kVA to active kW using rated power factor)" if (key == "pmax_ac_kw" and u == "kVA") else ""
        errors.append({
            "field": key,
            "code": "unsupported_unit",
            "message": f"Unsupported unit {u!r} for {key}; allowed: {list(allowed_units)}{hint}",
        })
        return None
    out: float | None = None
    if u == canonical_unit or (canonical_unit == "W" and u == "Wp") or (canonical_unit == "cycles" and u == "count"):
        out = raw_val
    elif canonical_unit == "m" and u == "mm":
        conversions.append({"field": key, "from": "mm", "to": "m", "factor": 0.001})
        out = raw_val * 0.001
    elif canonical_unit == "W" and u == "kW":
        conversions.append({"field": key, "from": "kW", "to": "W", "factor": 1000.0})
        out = raw_val * 1000.0
    elif canonical_unit == "kW" and u == "W":
        conversions.append({"field": key, "from": "W", "to": "kW", "factor": 0.001})
        out = raw_val * 0.001
    elif canonical_unit == "kW" and u == "MW":
        conversions.append({"field": key, "from": "MW", "to": "kW", "factor": 1000.0})
        out = raw_val * 1000.0
    elif canonical_unit == "kWh" and u == "MWh":
        conversions.append({"field": key, "from": "MWh", "to": "kWh", "factor": 1000.0})
        out = raw_val * 1000.0
    elif canonical_unit == "kWh" and u == "Wh":
        conversions.append({"field": key, "from": "Wh", "to": "kWh", "factor": 0.001})
        out = raw_val * 0.001
    elif canonical_unit == "%" and u == "ratio":
        conversions.append({"field": key, "from": "ratio", "to": "%", "factor": 100.0})
        out = raw_val * 100.0
    elif canonical_unit == "ratio" and u == "%":
        conversions.append({"field": key, "from": "%", "to": "ratio", "factor": 0.01})
        out = raw_val * 0.01
    elif canonical_unit == "mOhm" and u == "Ohm":
        conversions.append({"field": key, "from": "Ohm", "to": "mOhm", "factor": 1000.0})
        out = raw_val * 1000.0
    elif canonical_unit == "years" and u == "yr":
        out = raw_val
    elif canonical_unit == "%/degC" and u in ("%/C", "pct_per_degC"):
        out = raw_val
    elif canonical_unit == "count" and u in ("cells", "strings", "cycles"):
        out = raw_val
    elif canonical_unit == "mV/degC":
        if u == "mV/C":
            out = raw_val
        elif u in ("V/degC", "V/C", "V_per_degC"):
            conversions.append({"field": key, "from": u, "to": "mV/degC", "factor": 1000.0})
            out = raw_val * 1000.0
        elif u in ("%/degC", "%/C", "pct_per_degC"):
            voc = context_vals.get("voc_v")
            if isinstance(voc, (int, float)) and voc > 0:
                out = round((raw_val / 100.0) * voc * 1000.0, 4)
                conversions.append({"field": key, "from": u, "to": "mV/degC", "reference": f"Voc={voc}V"})
            else:
                errors.append({"field": key, "code": "missing_reference", "message": "Converting mu_voc from %/degC requires valid voc_v"})
                return None
    elif canonical_unit == "mA/degC":
        if u == "mA/C":
            out = raw_val
        elif u in ("A/degC", "A/C", "A_per_degC"):
            conversions.append({"field": key, "from": u, "to": "mA/degC", "factor": 1000.0})
            out = raw_val * 1000.0
        elif u in ("%/degC", "%/C", "pct_per_degC"):
            isc = context_vals.get("isc_a")
            if isinstance(isc, (int, float)) and isc > 0:
                out = round((raw_val / 100.0) * isc * 1000.0, 4)
                conversions.append({"field": key, "from": u, "to": "mA/degC", "reference": f"Isc={isc}A"})
            else:
                errors.append({"field": key, "code": "missing_reference", "message": "Converting mu_isc from %/degC requires valid isc_a"})
                return None
    else:
        errors.append({"field": key, "code": "unsupported_unit", "message": f"Unsupported unit {u!r} for {key}"})
        return None

    if out is None or not math.isfinite(out):
        errors.append({"field": key, "code": "numeric_overflow", "message": f"Converted value for {key} is non-finite"})
        return None
    return out


def normalize_datasheet_fields(
    component_type: str,
    raw_fields: dict[str, Any],
    units: dict[str, str] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Normalize field names and units without guessing missing fields."""
    ctype = str(component_type or "").strip().upper()
    if ctype == "BTR":
        ctype = "BESS"
    if ctype not in FIELD_SPECS:
        return {}, [], [{"field": "component_type", "code": "invalid_type", "message": f"Use PAN, OND, or BESS (got {component_type!r})"}]

    specs = FIELD_SPECS[ctype]
    extra_units = EXTRA_FIELD_UNITS[ctype]
    aliases = LEGACY_TO_CATALOG_KEY[ctype]
    errors: list[dict[str, Any]] = []
    conversions: list[dict[str, Any]] = []

    mapped: dict[str, Any] = {}
    for raw_k, raw_v in (raw_fields or {}).items():
        if raw_v is None:
            continue
        k = aliases.get(raw_k, raw_k)
        if k not in specs and k not in extra_units:
            errors.append({"field": raw_k, "code": "unknown_field", "message": f"Unknown datasheet field {raw_k!r} for {ctype}"})
            continue
        if k in mapped:
            errors.append({"field": k, "code": "duplicate_field", "message": f"Duplicate field {k!r} supplied via alias {raw_k!r}"})
            continue
        mapped[k] = raw_v

    unit_map: dict[str, str] = {}
    if units is not None:
        if not isinstance(units, dict):
            errors.append({"field": "units", "code": "invalid_units_map", "message": "units must be a JSON object"})
        else:
            for raw_uk, raw_uv in units.items():
                if not isinstance(raw_uk, str) or not isinstance(raw_uv, str) or not raw_uv.strip():
                    errors.append({"field": f"units.{raw_uk}", "code": "invalid_unit_value", "message": f"Unit for {raw_uk!r} must be a non-empty string"})
                    continue
                uk = aliases.get(raw_uk, raw_uk)
                if uk not in specs and uk not in extra_units:
                    errors.append({"field": f"units.{raw_uk}", "code": "unknown_unit_field", "message": f"Unit supplied for unknown field {raw_uk!r}"})
                    continue
                if uk not in mapped:
                    errors.append({"field": f"units.{raw_uk}", "code": "orphaned_unit", "message": f"Unit supplied for {raw_uk!r} without a corresponding field value"})
                    continue
                if uk in unit_map and unit_map[uk] != raw_uv.strip():
                    errors.append({"field": uk, "code": "duplicate_unit_alias", "message": f"Conflicting units supplied for {uk!r}: {unit_map[uk]!r} vs {raw_uv.strip()!r}"})
                    continue
                unit_map[uk] = raw_uv.strip()

    normalized: dict[str, Any] = {}
    deferred: list[tuple[str, Any]] = []
    for k, val in mapped.items():
        if k in ("mu_voc_mv_per_c", "mu_isc_ma_per_c"):
            deferred.append((k, val))
            continue
        spec = specs.get(k)
        if spec is not None and spec.value_kind == "str":
            if k in unit_map and unit_map[k] not in spec.allowed_units:
                errors.append({"field": k, "code": "unsupported_unit", "message": f"Unsupported unit {unit_map[k]!r} for string enum {k}"})
                continue
            if not isinstance(val, str) or not val.strip():
                errors.append({"field": k, "code": "invalid_string", "message": f"{k} must be a non-empty string"})
            else:
                normalized[k] = val.strip()
        elif spec is not None and spec.value_kind == "bool":
            if k in unit_map and unit_map[k] not in spec.allowed_units:
                errors.append({"field": k, "code": "unsupported_unit", "message": f"Unsupported unit {unit_map[k]!r} for boolean {k}"})
                continue
            if type(val) is not bool:
                errors.append({"field": k, "code": "invalid_bool", "message": f"{k} must be a strict boolean"})
            else:
                normalized[k] = val
        elif k in ("three_voltage_voltages", "three_voltage_effic_max", "three_voltage_effic_euro", "three_voltage_curves"):
            if k in unit_map:
                errors.append({"field": k, "code": "unsupported_unit", "message": f"Unit override is not supported for structured field {k}"})
                continue
            if k == "three_voltage_curves":
                if not isinstance(val, dict) or not val:
                    errors.append({"field": k, "code": "invalid_structure", "message": f"{k} must be a non-empty dict of ProfilPIOV1..3 curves"})
                    continue
                valid_curves: dict[str, list[list[float]]] = {}
                bad_curve = False
                for tag, pts in val.items():
                    if tag not in ("ProfilPIOV1", "ProfilPIOV2", "ProfilPIOV3") or not isinstance(pts, list) or not 4 <= len(pts) <= 11:
                        errors.append({"field": k, "code": "invalid_structure", "message": f"{k}.{tag} must be ProfilPIOV1..3 with 4..11 [p_in, p_out] points"})
                        bad_curve = True
                        break
                    clean_pts: list[list[float]] = []
                    for idx_p, pt in enumerate(pts):
                        if not isinstance(pt, (list, tuple)) or len(pt) != 2:
                            errors.append({"field": k, "code": "invalid_structure", "message": f"{k}.{tag}[{idx_p}] must be a [p_in, p_out] pair"})
                            bad_curve = True
                            break
                        px = _finite_number(pt[0], f"{k}.{tag}[{idx_p}][0]", errors)
                        py = _finite_number(pt[1], f"{k}.{tag}[{idx_p}][1]", errors)
                        if px is None or py is None:
                            bad_curve = True
                            break
                        clean_pts.append([px, py])
                    if bad_curve:
                        break
                    valid_curves[tag] = clean_pts
                if not bad_curve:
                    normalized[k] = valid_curves
            else:
                if not isinstance(val, (list, tuple)) or len(val) != 3:
                    errors.append({"field": k, "code": "invalid_structure", "message": f"{k} must be a list of exactly 3 finite numbers"})
                    continue
                nums: list[float] = []
                bad_seq = False
                for idx_i, item in enumerate(val):
                    n = _finite_number(item, f"{k}[{idx_i}]", errors)
                    if n is None:
                        bad_seq = True
                        break
                    nums.append(n)
                if not bad_seq:
                    if k == "three_voltage_voltages" and not (nums[0] < nums[1] < nums[2] and nums[0] > 0):
                        errors.append({"field": k, "code": "invalid_order", "message": "three_voltage_voltages must be 3 strictly increasing positive voltages"})
                        continue
                    if k != "three_voltage_voltages" and any(not 50.0 <= n <= 99.8 for n in nums):
                        errors.append({"field": k, "code": "out_of_range", "message": f"{k} values must be in [50.0, 99.8] %"})
                        continue
                    normalized[k] = nums
        else:
            num = _finite_number(val, k, errors)
            if num is None:
                continue
            if spec is not None:
                target_unit, allowed = spec.canonical_unit, spec.allowed_units
            else:
                target_unit, allowed = extra_units[k]
            conv = _convert_unit(
                k, num, unit_map.get(k), canonical_unit=target_unit, allowed_units=allowed,
                context_vals=normalized, conversions=conversions, errors=errors,
            )
            if conv is None:
                continue
            if spec is not None and spec.value_kind == "int":
                if not float(conv).is_integer():
                    errors.append({"field": k, "code": "invalid_int", "message": f"{k} must be an integer, got {conv}"})
                else:
                    normalized[k] = int(conv)
            else:
                normalized[k] = conv

    for k, val in deferred:
        spec = specs[k]
        num = _finite_number(val, k, errors)
        if num is None:
            continue
        conv = _convert_unit(
            k, num, unit_map.get(k), canonical_unit=spec.canonical_unit, allowed_units=spec.allowed_units,
            context_vals=normalized, conversions=conversions, errors=errors,
        )
        if conv is not None:
            normalized[k] = conv

    # Reassemble legacy scalar 3-voltage OND declarations into structured tuples when supplied.
    if ctype == "OND":
        for prefix, target_key in (
            ("v_nom_eff_", "three_voltage_voltages"),
            ("effic_max_v_", "three_voltage_effic_max"),
            ("effic_euro_v_", "three_voltage_effic_euro"),
        ):
            present = [f"{prefix}{i}" for i in (1, 2, 3) if f"{prefix}{i}" in normalized]
            if present:
                if len(present) != 3:
                    errors.append({"field": target_key, "code": "incomplete_three_voltage", "message": f"Supply all 3 keys {prefix}1..3 together"})
                elif target_key in normalized:
                    errors.append({"field": target_key, "code": "duplicate_field", "message": f"Do not mix {target_key} with {prefix}1..3"})
                else:
                    vals3 = [normalized.pop(f"{prefix}{i}") for i in (1, 2, 3)]
                    if target_key == "three_voltage_voltages" and not (vals3[0] < vals3[1] < vals3[2] and vals3[0] > 0):
                        errors.append({"field": target_key, "code": "invalid_order", "message": "three_voltage_voltages must be 3 strictly increasing positive voltages"})
                    elif target_key != "three_voltage_voltages" and any(not 50.0 <= n <= 99.8 for n in vals3):
                        errors.append({"field": target_key, "code": "out_of_range", "message": f"{target_key} values must be in [50.0, 99.8] %"})
                    else:
                        normalized[target_key] = vals3
                        conversions.append({
                            "field": target_key,
                            "from": f"{prefix}1..3",
                            "to": target_key,
                            "derived_from": [f"{prefix}1", f"{prefix}2", f"{prefix}3"],
                        })

        if "idc_max_a" not in normalized and "idc_max_per_mppt_a" in normalized and "nb_mppt" in normalized:
            prod = normalized["idc_max_per_mppt_a"] * normalized["nb_mppt"]
            if not math.isfinite(prod):
                errors.append({"field": "idc_max_a", "code": "numeric_overflow", "message": "Derived total idc_max_a overflows float"})
            else:
                normalized["idc_max_a"] = round(prod, 3)
                conversions.append({
                    "field": "idc_max_a",
                    "from": "idc_max_per_mppt_a * nb_mppt",
                    "to": "A",
                    "value": normalized["idc_max_a"],
                })
        if "effic_euro_pct" not in normalized and "effic_cec_pct" in normalized:
            normalized["effic_euro_pct"] = normalized["effic_cec_pct"]
            conversions.append({
                "field": "effic_euro_pct",
                "from": "effic_cec_pct",
                "to": "%",
                "derived_from": ["effic_cec_pct"],
                "note": "Used datasheet CEC weighted efficiency as EfficEuro",
            })

    if ctype == "PAN" and "is_bifacial" not in normalized and "bifaciality_factor" in normalized:
        bf = normalized["bifaciality_factor"]
        if isinstance(bf, (int, float)) and math.isfinite(bf):
            normalized["is_bifacial"] = bf > 0.0
            conversions.append({
                "field": "is_bifacial",
                "from": "bifaciality_factor",
                "to": "bool",
                "derived_from": ["bifaciality_factor"],
            })

    return normalized, conversions, errors


def compute_missing_and_confirmable(
    component_type: str,
    values: dict[str, Any],
    accepted_assumptions: set[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Classify missing fields into Tier-1 blocking questions and Tier-3 confirmable gaps."""
    ctype = "BESS" if component_type.upper() == "BTR" else component_type.upper()
    specs = FIELD_SPECS[ctype]
    missing_questions: list[dict[str, Any]] = []
    confirmable_gaps: list[dict[str, Any]] = []
    resolved_assumptions: dict[str, dict[str, Any]] = {}

    for key, spec in specs.items():
        if key in values:
            continue
        if spec.tier == 1:
            missing_questions.append({
                "field": key,
                "tier": 1,
                "unit": spec.canonical_unit,
                "allowed_units": list(spec.allowed_units),
                "question_zh": spec.question_zh,
                "question_en": spec.question_en,
                "example": spec.example,
            })
        elif spec.tier == 3:
            ref_val = _estimate_tier3_reference(ctype, key, values, spec)
            if key in accepted_assumptions:
                if ref_val is not None:
                    resolved_assumptions[key] = {
                        "value": ref_val,
                        "unit": spec.canonical_unit,
                        "note": spec.default_note,
                    }
            else:
                confirmable_gaps.append({
                    "field": key,
                    "tier": 3,
                    "unit": spec.canonical_unit,
                    "reference_value": ref_val,
                    "reference_note": spec.default_note,
                    "question_zh": spec.question_zh,
                    "question_en": spec.question_en,
                    "how_to_confirm": f"Supply {key} from datasheet, or include {key!r} in accepted_assumptions",
                })

    if ctype == "PAN" and values.get("is_bifacial") is True and "bifaciality_factor" not in values:
        missing_questions.append({
            "field": "bifaciality_factor",
            "tier": 1,
            "unit": "ratio",
            "allowed_units": ["ratio", "%"],
            "question_zh": "该组件标记为双面组件，手册标称双面率 BifacialityFactor 是多少？（如 0.80 或 80%）",
            "question_en": "Module is marked bifacial; what is its datasheet bifaciality factor (e.g. 0.80 or 80%)?",
            "example": "0.80",
        })
    if ctype == "BESS" and values.get("coupling_type") in ("ac_cabinet", "central_container") and "ac_voltage_v" not in values:
        missing_questions.append({
            "field": "ac_voltage_v",
            "tier": 1,
            "unit": "V",
            "allowed_units": ["V"],
            "question_zh": "交流耦合储能柜/集装箱的额定并网交流电压（V）是多少？（如 400V / 690V / 800V）",
            "question_en": "What is the AC-coupled BESS rated AC grid voltage (e.g. 400 V / 690 V / 800 V)?",
            "example": "400 V",
        })

    return missing_questions, confirmable_gaps, resolved_assumptions


def _estimate_tier3_reference(ctype: str, key: str, values: dict[str, Any], spec: FieldSpec) -> Any:
    if spec.default_value is not None:
        return spec.default_value
    try:
        res = _estimate_tier3_reference_raw(ctype, key, values)
    except (OverflowError, ZeroDivisionError, ValueError, TypeError):
        return None
    if isinstance(res, float) and not math.isfinite(res):
        return None
    return res


def _estimate_tier3_reference_raw(ctype: str, key: str, values: dict[str, Any]) -> Any:
    if ctype == "PAN" and key == "vmax_ul_v":
        return values.get("vmax_iec_v", 1500.0)
    if ctype == "OND":
        pnom_w = float(values.get("pnom_ac_kw", 0.0) or 0.0) * 1000.0
        if not math.isfinite(pnom_w):
            return None
        if key == "p_seuil_w" and pnom_w > 0:
            return round(max(5.0, 0.005 * pnom_w), 2)
        if key == "night_loss_w" and pnom_w > 0:
            return round(max(1.0, 0.0001 * pnom_w), 2)
        if key == "isc_max_per_mppt_a":
            idc_mppt = values.get("idc_max_per_mppt_a")
            if idc_mppt is None and values.get("idc_max_a") and values.get("nb_mppt"):
                idc_mppt = float(values["idc_max_a"]) / float(values["nb_mppt"])
            if idc_mppt and idc_mppt > 0:
                return round(float(idc_mppt) * 1.25, 2)
    if ctype == "BESS":
        chem = str(values.get("chemistry") or "LFP").upper()
        v_cell = 3.2 if chem == "LFP" else 3.65
        if key == "n_cells_s" and values.get("nominal_voltage_v"):
            ns_est = float(values["nominal_voltage_v"]) / v_cell
            if not math.isfinite(ns_est):
                return None
            return max(1, int(round(ns_est)))
        if key == "max_discharge_current_a" and values.get("rated_power_kw") and values.get("nominal_voltage_v"):
            p_kw = float(values["rated_power_kw"])
            v_nom = float(values["nominal_voltage_v"])
            if "aux_power_kw" in values and values["aux_power_kw"] is not None:
                aux_kw = float(values["aux_power_kw"])
            else:
                aux_kw = 0.05 if values.get("coupling_type") == "dc_hybrid" else round(max(0.2, 0.015 * p_kw), 3)
            eta_pcs = (float(values["pcs_efficiency_pct"]) / 100.0) if values.get("pcs_efficiency_pct") else 1.0
            i_raw = ((p_kw + max(0.0, aux_kw)) / max(0.5, eta_pcs)) * (1000.0 / v_nom)
            if not math.isfinite(i_raw) or not math.isfinite(i_raw * 100.0):
                return None
            return math.ceil(i_raw * 100.0) / 100.0
        if key == "max_charge_current_a" and values.get("rated_power_kw") and values.get("nominal_voltage_v"):
            p_kw = float(values["rated_power_kw"])
            v_nom = float(values["nominal_voltage_v"])
            i_raw = p_kw * (1000.0 / v_nom)
            if not math.isfinite(i_raw) or not math.isfinite(i_raw * 100.0):
                return None
            return math.ceil(i_raw * 100.0) / 100.0
        if key == "aux_power_kw" and values.get("rated_power_kw"):
            if values.get("coupling_type") == "dc_hybrid":
                return 0.05
            return round(max(0.2, 0.015 * float(values["rated_power_kw"])), 3)
        if key == "coulombic_efficiency":
            return 0.97 if chem == "LFP" else 0.96
        if key == "lifetime_years_20c":
            return 15.0 if chem == "LFP" else 12.0
        if key == "internal_resistance_mohm" and values.get("rated_energy_kwh") and values.get("nominal_voltage_v"):
            cap_ah = (float(values["rated_energy_kwh"]) / float(values["nominal_voltage_v"])) * 1000.0
            if not math.isfinite(cap_ah):
                return None
            n_par = max(1, int(values.get("n_cells_p") or 1))
            per_str_i10 = (cap_ah / n_par) / 10.0
            ir_mv = 15.0 if chem == "LFP" else 18.0
            return round(max(0.1, ir_mv / max(0.1, per_str_i10)), 3)
    return None
