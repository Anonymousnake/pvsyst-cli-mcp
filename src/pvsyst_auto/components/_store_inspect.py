"""Pure component inspection, parsing, and electrical qualification helpers."""
from __future__ import annotations
import hashlib
import math
import re
from pathlib import Path
from pvsyst_auto.pvobject import FIELD
from pvsyst_auto.components.builder import battery_curve_inventory
from pvsyst_auto.components.electrical import electrical_inventory
from pvsyst_auto.components.editor import OBJECT_CLOSE_ALIAS, PAN_ALIASES, PAN_DIMENSIONS, curve_inventory, objects, pan_validation_fields
from pvsyst_auto.native.builtin_btr import parse_btr_electrical

KINDS = {
    "PAN": ("PVmodules", "PVModules", "pvModule"),
    "OND": ("Inverters", "Inverters", "pvGInverter"),
    "BTR": ("Batteries", "Batteries", "pvBattery"),
    "GEN": ("Gensets", "Gensets", "pvGenerator"),
    "REV": ("Sellers", "Sellers", "pvAddress"),
}
COMMON_EDIT = frozenset(("Manufacturer", "Model", "DataSource"))
EDITABLE = {
    "PAN": COMMON_EDIT | {"PNom", "ISC", "Isc", "Voc", "Imp", "Vmp", "MuISC", "muISC", "muVocSpec"},
    "OND": COMMON_EDIT | {"PNomConv", "PMaxOUT", "VMppMin", "VMPPMax", "VAbsMax", "EfficMax", "EfficEuro"},
    "BTR": COMMON_EDIT | {"CapNomC10", "CapaRef", "AlphaSOC"},
    "GEN": COMMON_EDIT | {"TypeGen", "PNomGen", "CFuelHor"},
    "REV": frozenset({"Comment", "Person", "Address", "Town", "Country"}),
}
NUMERIC = set().union(*(f - COMMON_EDIT - {"BattTechnol", "TypeGen"} for k, f in EDITABLE.items() if k != "REV")) - {"Isc", "muISC"}
REQUIRED = {
    "PAN": ("Version", "Flags", "Manufacturer", "Model", "Technol", "NCelS", "NCelP", "NDiode", "PNom", "GRef", "TRef", "Absorb", "ISC", "Voc", "Imp", "Vmp", "MuISC", "muVocSpec"),
    "OND": ("Version", "Flags", "Manufacturer", "Model", "Converter", "PNomConv", "PMaxOUT", "VMppMin", "VMPPMax", "VAbsMax", "EfficMax", "ProfilPIO"),
    "BTR": ("Version", "Flags", "Manufacturer", "Model", "BattTechnol", "CapNomC10", "AlphaSOC"),
    "GEN": ("Version", "Flags", "Manufacturer", "Model", "TypeGen", "PNomGen", "CFuelHor"),
    "REV": ("Version", "Flags", "Comment"),
}
MAX_BYTES = 2_000_000

def inspect_curves(kind: str, text: str) -> dict:
    return battery_curve_inventory(text) if kind == "BTR" else curve_inventory(kind, text)

class ComponentInspectionMixin:
    @staticmethod
    def _text(kind: str, data: bytes) -> tuple[str, str | None]:
        if kind == "PAN" and data[:9] == b"pvModule;":
            return "legacy-binary", None
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError("Component is neither supported UTF-8 text nor legacy PAN") from exc
        if "\x00" in text or not text.startswith(f"PVObject_={KINDS[kind][2]}"):
            raise ValueError("Component object type or format does not match extension")
        return "text", text

    @staticmethod
    def _fields(text: str) -> dict[str, list[str]]:
        fields: dict[str, list[str]] = {}
        for line in text.splitlines():
            if match := FIELD.fullmatch(line):
                fields.setdefault(match[1], []).append(match[2])
        return fields

    @staticmethod
    def _owned_identity(text: str, fields: dict[str, list[str]]) -> dict[str, list[str]]:
        blocks = objects(text)
        owners = [b for b in blocks if b.path == "PVObject_Commercial"] + [b for b in blocks if not b.path]
        checked = dict(fields)
        for key in ("Manufacturer", "Model"):
            checked.pop(key, None)
            if (owner := next((b for b in owners if key in b.fields), None)) is not None:
                checked[key] = [v for _, v in owner.fields[key]]
        return checked

    @staticmethod
    def _require_valid(result: dict, *, complete: bool = False) -> None:
        if result["structural_errors"] or result.get("known_value_errors"):
            raise ValueError("Invalid component: " + "; ".join(result["structural_errors"] + result.get("known_value_errors", [])))
        if complete and result["format"] != "text":
            raise ValueError("Legacy binary PAN cannot be used as an editable template")
        if complete and result["warnings"]:
            raise ValueError("Incomplete template: " + "; ".join(result["warnings"]))

    def _inspect(self, kind: str, data: bytes) -> dict:
        if len(data) > MAX_BYTES:
            raise ValueError("Component file exceeds 2 MB limit")
        format_name, text = self._text(kind, data)
        result = {"type": kind, "format": format_name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        if text is None:
            return {**result, "structural_errors": [], "warnings": ["Legacy binary PAN: inspect by filename and copy bytes only"]}
        lines = [line.strip() for line in text.splitlines() if line.strip()]
        errors = []
        if not lines or lines[0] != f"PVObject_={KINDS[kind][2]}":
            errors.append("Invalid top-level object header")
        if not lines or lines[-1] != f"End of PVObject {KINDS[kind][2]}":
            errors.append("Invalid top-level object closing tag")
        stack = []
        for line in lines:
            start = re.fullmatch(r"PVObject_[A-Za-z0-9_]*\s*=\s*(pv[A-Za-z0-9_]+)", line)
            nested = re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\s*=\s*(TConverter|TCubicProfile)", line)
            end = re.fullmatch(r"End of (?:PVObject )?(pv[A-Za-z0-9_]+|TConverter|TCubicProfile|TAgeing)", line)
            if start or nested:
                stack.append((start or nested)[1])
            elif end and (not stack or stack.pop() != OBJECT_CLOSE_ALIAS.get(end[1], end[1])):
                errors.append(f"Unmatched closing tag: {line}")
        if stack:
            errors.append("Unclosed nested object or curve")
        fields = self._fields(text)
        if kind != "REV" and fields.get("PVObject_Commercial") != ["pvCommercial"]:
            errors.append("Expected one pvCommercial subobject")
        if kind == "OND" and (fields.get("Converter") != ["TConverter"] or fields.get("ProfilPIO") != ["TCubicProfile"]):
            errors.append("Expected TConverter and TCubicProfile subobjects")
        checked_fields = fields
        if not errors:
            try:
                checked_fields = pan_validation_fields(text) if kind == "PAN" else self._owned_identity(text, fields)
            except ValueError as exc:
                errors.append(str(exc))
        if kind == "BTR":
            technol = (checked_fields.get("BattTechnol") or [""])[0].casefold().removeprefix("bt")
            missing = [n for n in ("Version", "Flags", "Manufacturer", "Model", "BattTechnol") if n not in checked_fields]
            if technol.startswith("li_"):
                if "CapNomC10" not in checked_fields and "CapaRef" not in checked_fields:
                    missing.append("CapNomC10 or CapaRef")
            else:
                missing.extend(n for n in ("CapNomC10", "AlphaSOC") if n not in checked_fields)
        else:
            missing = [n for n in REQUIRED[kind] if n not in checked_fields]
        if kind == "PAN":
            missing.extend(f"{root} or PVObject_Commercial/{form}" for form, root in PAN_DIMENSIONS.items()
                           if root not in checked_fields and form not in checked_fields)
        return {**result, "manufacturer": checked_fields.get("Manufacturer", [None])[0],
                "model": checked_fields.get("Model", [None])[0], "fields": fields, "structural_errors": errors,
                "warnings": [f"Missing verified field: {n}" for n in missing],
                "known_value_errors": self._numeric_errors(kind, checked_fields)}

    @staticmethod
    def _numeric_errors(kind: str, fields: dict[str, list[str]]) -> list[str]:
        errors = []
        numeric = (NUMERIC | {"NCelS", "NCelP", "NDiode", "LargApp", "LongApp", "GRef", "Absorb", "CapaRef"}) & fields.keys()
        if kind == "PAN":
            numeric |= {"Width", "Height"} & fields.keys()
        if kind == "BTR":
            numeric |= {"NCellSerie", "NCellParall", "NBlockSerie", "NBlockParall", "VNomCell",
                        "VMinDischarge", "VMax_Charge", "IMaxCharge", "IMaxDischarge",
                        "ResInterne", "EfficI", "SOHEOL", "DureeVie20"} & fields.keys()
        values = {}
        for fld in numeric:
            try:
                if len(fields[fld]) != 1:
                    raise ValueError()
                val = float(fields[fld][0])
                if not math.isfinite(val):
                    raise ValueError()
                values[fld] = val
            except ValueError:
                errors.append(f"{fld} must be one finite number")
        positive = {"PAN": ("PNom", "ISC", "Voc", "Imp", "Vmp", "NCelS", "NCelP", "NDiode", "LargApp", "LongApp", "Width", "Height", "GRef"),
                    "OND": ("PNomConv", "PMaxOUT", "VMppMin", "VMPPMax", "VAbsMax"),
                    "BTR": ("CapNomC10", "NCellSerie", "NCellParall", "NBlockSerie", "NBlockParall",
                            "VNomCell", "VMinDischarge", "VMax_Charge", "IMaxCharge", "IMaxDischarge",
                            "ResInterne", "DureeVie20"),
                    "GEN": ("PNomGen", "CFuelHor")}.get(kind, ())
        for fld in positive:
            if fld in values and values[fld] <= 0:
                errors.append(f"{fld} must be greater than zero")
        if kind == "BTR":
            if "Flags" in fields and not re.fullmatch(r"\$[0-9A-Fa-f]+", fields["Flags"][0].strip()):
                errors.append("Flags must be a hexadecimal PVsyst flag such as $0000")
            for int_fld in ("NCellSerie", "NCellParall", "NBlockSerie", "NBlockParall"):
                if int_fld in values and not values[int_fld].is_integer():
                    errors.append(f"{int_fld} must be an integer")
            if "NCellSerie" in values and values["NCellSerie"] > 48:
                errors.append("NCellSerie must be <= 48 per block for PVsyst 8.1 CLI compatibility (factor higher series counts with NBlockSerie using 2 <= NCellSerie <= 21(NMC)/25(LFP))")
            cat_val = (fields.get("Category") or [""])[0].strip()
            if cat_val.casefold() == "batterymodule" and "NCellSerie" in values and "VNomCell" in values:
                if int(values["NCellSerie"]) == 1 and int(values.get("NBlockSerie", 1)) > 1:
                    errors.append("Category=BatteryModule with NCellSerie=1 and NBlockSerie > 1 is rejected by PVsyst 8.1 CLI; use NCellSerie >= 2")
                blk_v = values["VNomCell"] * values["NCellSerie"]
                if blk_v > 86.0 + 1e-6:
                    errors.append(
                        f"Category=BatteryModule single-block voltage ({blk_v:.1f} V = {int(values['NCellSerie'])}S * {values['VNomCell']:.2f} V) "
                        "exceeds PVsyst 8.1 CLI BatteryModule limit (~85 V/block); factor into NCellSerie x NBlockSerie (<= 80 V/block) or set variant NBattSerie"
                    )
            if "AlphaSOC" in values:
                technol = (fields.get("BattTechnol") or [""])[0].casefold().removeprefix("bt")
                lo_a, hi_a = (0.12, 0.90) if technol.startswith("li_") else (0.16, 0.22)
                if not lo_a <= values["AlphaSOC"] <= hi_a:
                    errors.append(f"AlphaSOC must be between {lo_a:.2f} and {hi_a:.2f}")
            if all(k in values for k in ("VMinDischarge", "VNomCell", "VMax_Charge")):
                if not (values["VMinDischarge"] < values["VNomCell"] < values["VMax_Charge"]):
                    errors.append("Battery cell voltages must satisfy VMinDischarge < VNomCell < VMax_Charge")
            for frac_fld in ("EfficI", "SOHEOL"):
                if frac_fld in values and not (0.0 < values[frac_fld] <= 1.0):
                    errors.append(f"{frac_fld} must be within (0, 1]")
        if kind == "PAN":
            errors.extend(f"{f} must be an integer" for f in ("NCelS", "NCelP", "NDiode") if f in values and not values[f].is_integer())
            errors.extend(f"{hi} must be greater than {lo}" for hi, lo in (("Voc", "Vmp"), ("ISC", "Imp"))
                          if hi in values and lo in values and values[hi] <= values[lo])
        if kind == "OND":
            if all(k in values for k in ("VMppMin", "VMPPMax", "VAbsMax")) and not values["VMppMin"] < values["VMPPMax"] <= values["VAbsMax"]:
                errors.append("Inverter voltage limits must be ordered")
            errors.extend(f"{f} must be within (0, 100]" for f in ("EfficMax", "EfficEuro") if f in values and not 0 < values[f] <= 100)
        return errors

    @staticmethod
    def _parse_float(values: list[str] | None) -> float | None:
        if not values:
            return None
        try:
            num = float(values[0])
            return num if math.isfinite(num) else None
        except (TypeError, ValueError):
            return None

    def _extract_specs(self, kind: str, text: str | None) -> dict:
        if not text:
            return {}
        fields = self._fields(text)
        specs: dict = {}
        key_maps = {
            "PAN": (("PNom", "pnom_w"), ("Voc", "voc_v"), ("Vmp", "vmp_v"), ("Imp", "imp_a"), ("BifacialityFactor", "bifaciality_factor")),
            "OND": (("PNomConv", "pnom_ac_kw"), ("PMaxOUT", "pmax_ac_kw"), ("VMppMin", "vmpp_min_v"), ("VMPPMax", "vmpp_max_v"), ("VAbsMax", "vabs_max_v"), ("EfficMax", "effic_max_pct")),
        }
        for raw_key, out_key in key_maps.get(kind, ()):
            if (val := self._parse_float(fields.get(raw_key))) is not None:
                specs[out_key] = val
        if kind == "PAN":
            if (isc := self._parse_float(fields.get("ISC") or fields.get("Isc"))) is not None:
                specs["isc_a"] = isc
            flags_raw = (fields.get("Flags") or [""])[0]
            flag_bifi = bool(re.fullmatch(r"\$[0-9a-fA-F]{1,8}", flags_raw) and (int(flags_raw[1:], 16) & 0x00800000))
            specs["bifacial"] = bool(flag_bifi or (specs.get("bifaciality_factor") is not None and specs["bifaciality_factor"] > 0))
            for raw, key in (("VMaxIEC", "v_max_iec"), ("VMaxUL", "v_max_ul")):
                if (voltage := self._parse_float(fields.get(raw))) is not None:
                    specs[key] = voltage
            vmax = max((specs[k] for k in ("v_max_iec", "v_max_ul") if k in specs), default=None)
            if vmax is not None:
                specs["vmax_v"] = specs["max_system_voltage_v"] = vmax
        elif kind == "OND":
            if "pnom_ac_kw" in specs:
                specs["pnom_w"] = round(specs["pnom_ac_kw"] * 1000.0, 2)
            if (mppt := self._parse_float(fields.get("NbMPPT"))) is not None:
                specs["nb_mppt"] = int(mppt)
        elif kind == "BTR":
            specs.update(parse_btr_electrical(text))
        elif kind == "GEN":
            if (pgen := self._parse_float(fields.get("PNomGen"))) is not None:
                specs["pnom_gen_kva"] = pgen
                specs["pnom_w"] = round(pgen * 1000.0, 2)
        return specs
