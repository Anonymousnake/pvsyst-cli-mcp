"""Read electrical fields in their owning native objects."""
from __future__ import annotations

import math

from pvsyst_auto.components.editor import PAN_ALIASES, objects, pan_blocks


def electrical_inventory(kind: str, text: str) -> dict:
    """Read declared reference-point parameters in their owning PAN/OND/BTR objects."""
    result = {"fields": {}, "issues": [], "unverified": []}
    try:
        blocks = objects(text)
        root, = [b for b in blocks if not b.path]
        categorical = {}
        if kind == "PAN":
            root, _ = pan_blocks(text)
            specs = {k: (u, root) for k, u in (("PNom", "W"), ("GRef", "W/m2"), ("TRef", "degC"), ("Voc", "V"),
                                               ("Vmp", "V"), ("Imp", "A"), ("ISC", "A"), ("VMaxIEC", "V"), ("VMaxUL", "V"))}
            categorical["Technol"] = ("Technol", None, root, None)
            for name in ("muVocSpec", "MuISC", "muISC", "muPmpReq"):
                if name in root.fields:
                    result["unverified"].append({"field": name, "raw": [v[:256] for _, v in root.fields[name]], "unit": None,
                        "reason": "Serialized coefficient units/model use require separate verification; no conversion assumed"})
        elif kind == "BTR":
            specs = {k: (u, root) for k, u in (("CapNomC10", "Ah"), ("VNomCell", "V"), ("NCellSerie", "count"),
                                               ("NCellParall", "count"), ("ResInterne", "Ohm"), ("EfficI", "ratio"),
                                               ("IMaxCharge", "A"), ("IMaxDischarge", "A"))}
        else:
            conv, = [b for b in blocks if b.path == "Converter" and b.object_type == "TConverter"]
            result["modes"] = {n: conv.fields[n][0][1] if len(conv.fields.get(n, [])) == 1 else None
                               for n in ("ModeOper", "CompPMax", "CompVMax", "IsHybrid")}
            specs = {**{k: (u, conv) for k, u in (("PNomConv", "kW"), ("PMaxOUT", "kW"), ("VMppMin", "V"),
                                                  ("VMPPMax", "V"), ("VAbsMax", "V"), ("VOutConv", "V"),
                                                  ("IDCMax", "A"), ("IMaxDC", "A"))},
                     **{k: ("count", root) for k in ("NbInputs", "NbMPPT", "NbInputsMain", "NbInputsSec")},
                     **{k: ("A", root) for k in ("IscMaxMain", "IscMaxSec")}}
            categorical["phases"] = ("MonoTri", "count", conv, {"Mono": 1, "Tri": 3})
        for name, (key, unit, owner, mapping) in categorical.items():
            values = owner.fields.get(key, [])
            value = None
            if len(values) == 1:
                raw = values[0][1]
                value = mapping.get(raw) if mapping is not None else raw or None
            status = "declared" if value is not None else "missing" if not values else "ambiguous" if len(values) > 1 else "invalid"
            result["fields"][name] = {"value": value, "unit": unit, "status": status, "path": owner.path or "root",
                                      "source_key": key if len(values) == 1 else None}
            if status != "declared":
                result["issues"].append(f"{name}: {status}; not a verified design constraint")
        for name, (unit, owner) in specs.items():
            aliases = PAN_ALIASES.get(name, (name,)) if kind == "PAN" else (name,)
            values = [(alias, raw) for alias in aliases for _, raw in owner.fields.get(alias, [])]
            value, status = None, "missing" if not values else "ambiguous"
            if len(values) == 1:
                try:
                    value = float(values[0][1])
                    if not math.isfinite(value) or (name != "TRef" and value <= 0) or (unit == "count" and not value.is_integer()):
                        status = "not_declared" if name == "IDCMax" and value == 0 else "invalid"
                        value = 0 if status == "not_declared" else None
                    else:
                        status = "declared"
                        if unit == "count":
                            value = int(value)
                except ValueError:
                    status = "invalid"
            result["fields"][name] = {"value": value, "unit": unit, "status": status, "path": owner.path or "root",
                                      "source_key": values[0][0] if len(values) == 1 else None}
            if status != "declared":
                result["issues"].append(f"{name}: {status}; not a verified design constraint")
        if kind == "OND":
            if result["modes"].get("IsHybrid") == "True":
                result["unverified"].append({"field": "IsHybrid", "unit": None,
                    "reason": "OND IsHybrid=True is catalog metadata only; PVsyst 8.1.7 only simulates Common AC Bus grid storage (pvGridStorage) and does not expose DC-coupled battery ports"})
            result["unverified"].append({"field": "per_MPPT_limits", "unit": None,
                "reason": "Converter current and hardware MPPT counts do not establish per-input limits, short-circuit ratings or string allocation"})
        result["status"] = "readable" if result["fields"] else "unreadable"
    except ValueError as exc:
        result.update(status="unreadable", issues=[str(exc)])
    return result
