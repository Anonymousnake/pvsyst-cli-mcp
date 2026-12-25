"""Bind one sourced active limit at either injection or the inverter terminals."""
from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
import hashlib
import math
from pathlib import Path

from pvsyst_auto.energy._system_controls import power_controls_state, replace_power_controls
from pvsyst_auto.native.load_records import grid_limit_state, replace_grid_limit
from pvsyst_auto.results import fingerprint, interval_energy_factor, iter_result_csv, result_units
from ._design_facts_extract import _APPROVAL_LABELS, _INJECTION_LIMITS, _key


FIELD = "grid_export_limit_kw"


def _label(fact):
    return _key(str((fact.get("source") or {}).get("label", "")))


def resolve_limit(report):
    if not report:
        return None
    if any(resolve_limit(group) for group in report.get("group_briefs", ())):
        raise ValueError("A grouped export limit cannot be allocated to individual designs")
    selected = report.get("resolved", {}).get(FIELD)
    facts = report.get("facts", ())
    candidates = [fact for fact in facts if fact.get("field") == FIELD]
    conflicts = [item for item in report.get("conflicts", ()) if item.get("field") == FIELD]
    if selected is None and not candidates and not conflicts:
        return None
    matching = [fact for fact in facts if fact.get("id") == selected]
    if not selected or len(matching) != 1 or matching[0] not in candidates or report.get("issues"):
        raise ValueError("Resolve the grid export limit and source conflicts before native design")
    fact = matching[0]
    if all(_label(item) in _APPROVAL_LABELS for item in candidates):
        return None
    if _label(fact) not in _INJECTION_LIMITS:
        raise ValueError("Select an explicit active grid export limit; capacity approvals do not authorize injection control")
    if any(item.get("status") in {"invalid", "unknown"} and _label(item) not in _APPROVAL_LABELS
           for item in candidates):
        raise ValueError("Resolve the unknown or invalid grid export limit before native design")
    source = fact.get("source") or {}
    if (fact.get("status") not in {"design", "grid_approval", "single_line", "schedule"}
            or source.get("kind") != fact["status"] or not source.get("source_id") or fact.get("depends_on")):
        raise ValueError("Require an explicit design or approval source for the grid export limit")
    if (fact.get("unit") != "kW" or "va" in str(fact.get("raw_unit")).casefold()
            or any(item.get("point", "injection") != "injection" or item.get("quantity", "active") != "active"
                   for item in (fact, source, fact.get("scope") or {}))):
        raise ValueError("Only active kW at the grid injection point is supported")
    value = fact.get("value")
    if (type(value) not in (float, int) or not 0 < value <= 1e7
            or Decimal(str(value)) % Decimal("0.1")):
        raise ValueError("Require a positive finite grid export limit in 0.1 kW increments")
    if any(item.get("selected") != selected or selected not in item.get("facts", ()) for item in conflicts) or any(
        item.get("value") != value and not any(item.get("id") in row.get("facts", ()) for row in conflicts)
        for item in candidates
    ):
        raise ValueError("Conflicting grid export limits require an explicit source decision")
    return {"requested": {"fact_id": selected, "source_id": source["source_id"], "limit_kw": value,
                          "quantity": "active", "point": "injection"}}


def terminal_request(limit):
    if limit is None:
        return None
    if not isinstance(limit, dict) or set(limit) != {"max_active_kw", "source"}:
        raise ValueError("Require a documented aggregate inverter max_active_kw and source")
    value, source = limit["max_active_kw"], limit["source"]
    if (type(value) not in (int, float) or not 0 < value <= 1e7 or Decimal(str(value)) % Decimal("0.1")
            or not isinstance(source, str) or not 1 <= len(source.strip()) <= 500):
        raise ValueError("Require a sourced positive active inverter limit in 0.1 kW increments")
    return {"requested": {"limit_kw": value, "source": source, "quantity": "active", "point": "inverter"}}


def bound_limit(evidence):
    if not evidence:
        return None
    expected = resolve_limit(evidence.get("source_report"))
    receipt = evidence.get("grid_export_limit")
    terminal = terminal_request(evidence.get("inverter_limit"))
    if terminal or evidence.get("inverter_terminal") is not None:
        if expected or receipt is not None or terminal != evidence.get("inverter_terminal"):
            raise ValueError("Conflicting grid and inverter limits or stale inverter limit evidence")
        return evidence["inverter_terminal"]
    if expected is None and receipt is None:
        return None
    if not expected or receipt != expected:
        raise ValueError("Grid limit request differs from the resolved source fact")
    return receipt


def _readbacks(store, lines, requested):
    _, system = store._sections(lines)
    direct = grid_limit_state(lines, system)
    controls = power_controls_state(lines, system)
    combined = controls.get("grid_limit") or {}
    limit = requested["limit_kw"]
    common = {"mode": "constant", "point": requested["point"], "separate_loss": requested["point"] == "injection"}
    if (direct != {**common, "limit_kw": limit} or controls.get("mode") != "configured"
            or combined != {**common, "limit": limit, "quantity": "active"}):
        raise ValueError(f"Native grid limit and power controls do not confirm the requested active {requested['point']} limit")
    return {"grid_limit": direct, "power_controls": combined}


def terminal_controls(evidence):
    if not evidence:
        return None
    return {"power_factor": {"mode": "none", "pnom_limit": "native"},
            "grid_limit": {"mode": "constant", "limit": evidence["requested"]["limit_kw"],
                           "point": "inverter", "quantity": "active", "separate_loss": False}}


def revision_terminal(store, lines, parameters, record):
    terminal = terminal_request(record.get("inverter_limit"))
    if terminal:
        if any(row["values"].get("FieldType") != "FixedPlane" for row in parameters["orientations"]):
            raise ValueError("Inverter limits require fixed PV-only orientations")
        stage_limit(store, "".join(lines), terminal)
        record["inverter_terminal"] = terminal
    return terminal


def stage_limit(store, text, evidence):
    _, lines = store._text(text.encode("utf-8"))
    _, system = store._sections(lines)
    requested = evidence["requested"]
    limit = requested["limit_kw"]
    direct = grid_limit_state(lines, system)
    if direct.get("mode") == "constant":
        _readbacks(store, lines, requested)
        return text
    if requested["point"] == "inverter":
        controls = power_controls_state(lines, system)
        if direct.get("mode") != "none" or controls.get("mode") != "configured":
            raise ValueError("Require a plain PV-only grid system without PF, load, storage or other controls")
        replace_power_controls(lines, system, terminal_controls(evidence))
    else:
        replace_grid_limit(lines, system, {"mode": "constant", "limit_kw": limit})
    _readbacks(store, lines, requested)
    return ("\ufeff" if text.startswith("\ufeff") else "") + "".join(lines)


def clone_with_limit(store, cfg, variant, original, staged, source_data):
    """Publish the capped active member together with unchanged sibling snapshots."""
    members = {}
    for name, expected in original["files"].items():
        member = Path(name).suffix[1:].upper()
        data = store._read(store._path(cfg.template_project, None if member == "PRJ" else member))
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Template changed during grid limit staging")
        if member == variant and data != source_data:
            raise ValueError("Template differs from the staged grid limit source")
        members[member] = data.decode("utf-8")
    members[variant] = staged
    created = store.create_project(cfg.new_project, members.pop("PRJ"), members)
    return {**created, "source_project": cfg.template_project}


def verify_saved_limit(store, project, variant, evidence):
    if not evidence:
        return
    data = store._read(store._path(project, variant))
    _, lines = store._text(data)
    readbacks = _readbacks(store, lines, evidence["requested"])
    evidence["applied"] = {**readbacks, "variant": variant, "variant_sha256": hashlib.sha256(data).hexdigest()}


def observe_limit(path, evidence):
    """Check injection only. The independent inverter audit uses EOutInv, never E_Grid."""
    if not evidence or evidence["requested"].get("point") == "inverter":
        return
    before = fingerprint(path)
    unit = result_units(path, strict=True).get("E_Grid")
    factor = interval_energy_factor(unit, 60)
    if not factor:
        raise ValueError("Require E_Grid with explicit energy or power units")
    peak, rows, excess = -math.inf, 0, 0
    limit = evidence["requested"]["limit_kw"]
    for headers, row in iter_result_csv(path, strict=True):
        if not rows:
            if headers.count("E_Grid") != 1:
                raise ValueError("Require one E_Grid export column")
            index = headers.index("E_Grid")
            expected = datetime(row[0].year, 1, 1)
            end = datetime(row[0].year + 1, 1, 1)
        if row[0] != expected or not isinstance(row[index], (float, int)):
            raise ValueError("Require aligned hourly E_Grid samples")
        power = row[index] * factor
        if not math.isfinite(power):
            raise ValueError("Require finite hourly E_Grid samples")
        peak = max(peak, power)
        excess += power > limit + 1e-9
        rows += 1
        expected += timedelta(hours=1)
    if not rows or expected != end or fingerprint(path) != before:
        raise ValueError("Require an unchanged complete hourly E_Grid calendar")
    evidence["observed"] = {"column": "E_Grid", "unit": unit, "step_minutes": 60, "rows": rows,
                            "peak_kw": peak, "exceeding_hours": excess, "csv_sha256": before,
                            "scope": "Hourly average export bound; not measured curtailment"}
    if excess:
        raise ValueError(f"Hourly grid export exceeds the applied {limit:g} kW limit in {excess} hours")
