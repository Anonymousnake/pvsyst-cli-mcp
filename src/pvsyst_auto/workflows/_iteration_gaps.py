"""Rank gaps in one existing simulate_design result without running PVsyst."""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
import json
import math
import re

from ._gap_evidence import (
    field_key, inspect_messages, inspect_runtime, inspect_sources, label, mapping, material, reports, sequence, source,
)

__all__ = ["rank_gaps"]

_SHA256 = re.compile(r"[0-9a-fA-F]{64}\Z")
_SEVERITY = {"blocker": 0, "conflict": 1, "missing": 2, "assumption": 3, "warning": 4, "comparison": 5}
_LEVEL = {
    "blocker": "workflow_reported_blocker",
    "conflict": "sources_or_model_conflict",
    "missing": "source_evidence_missing",
    "assumption": "declared_or_inferred_basis",
    "warning": "workflow_reported_warning",
    "comparison": "verified_native_pair",
}
_GROUPED_RESULT = {"sharding_summary", "sensitivity", "sensitivity_summary", "scenario_results", "group_results"}


def _canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _json_value(value):
    if value is None or type(value) in (bool, str, int):
        return value
    if type(value) is float and math.isfinite(value):
        return int(value) if value.is_integer() else value
    if isinstance(value, list):
        return [_json_value(v) for v in value]
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {key: _json_value(val) for key, val in value.items()}
    raise ValueError("Change values must be finite JSON data")


def _energy(value):
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _comparison(raw, index):
    if not isinstance(raw, dict):
        return None, "invalid_record"
    field = label(raw.get("field"))
    sha = label(raw.get("control_sha256"))
    baseline, trial = label(raw.get("baseline_id")), label(raw.get("trial_id"))
    base_kwh, trial_kwh = _energy(raw.get("baseline_kwh")), _energy(raw.get("trial_kwh"))
    if raw.get("verified") is not True:
        return None, "verification_not_true"
    if not field or not re.fullmatch(r"[^\s\x00-\x1f]{1,200}", field):
        return None, "invalid_field"
    if not _SHA256.fullmatch(sha):
        return None, "invalid_control_sha256"
    if not baseline or not trial or baseline == trial:
        return None, "missing_or_identical_run_ids"
    if base_kwh is None or trial_kwh is None or not math.isfinite(trial_kwh - base_kwh):
        return None, "missing_or_invalid_kwh"
    if not {"from_value", "to_value"} <= raw.keys():
        return None, "missing_change_values"
    try:
        left, right = (_canonical(_json_value(raw[key])) for key in ("from_value", "to_value"))
    except (ValueError, RecursionError):
        return None, "invalid_change_values"
    if left == right:
        return None, "no_single_variable_change"
    return {"field": field, "field_key": field_key(field), "control_sha256": sha.lower(), "verified": True,
            "baseline_id": baseline, "trial_id": trial, "baseline_kwh": base_kwh, "trial_kwh": trial_kwh,
            "delta_kwh": trial_kwh - base_kwh, "from_value": deepcopy(raw["from_value"]), "to_value": deepcopy(raw["to_value"]),
            "source": source(f"comparisons[{index}]")}, (left, right)


def _pairs(comparisons):
    pending, excluded = [], []
    energy_by_run, change_by_pair = defaultdict(set), defaultdict(set)
    for index, raw in enumerate(comparisons):
        pair, change = _comparison(raw, index)
        if pair is None:
            excluded.append({"index": index, "field": label(mapping(raw).get("field")) or None,
                             "reason": change, "source": source(f"comparisons[{index}]")})
            continue
        sha, baseline, trial = (pair[key] for key in ("control_sha256", "baseline_id", "trial_id"))
        energy_by_run[sha, baseline].add(pair["baseline_kwh"])
        energy_by_run[sha, trial].add(pair["trial_kwh"])
        identity = (pair["field"], *change)
        change_by_pair[sha, baseline, trial].add(identity)
        pending.append((index, pair, (sha, baseline, trial), identity))
    usable, seen = [], set()
    for index, pair, ids, identity in pending:
        sha, baseline, trial = ids
        if len(energy_by_run[sha, baseline]) > 1 or len(energy_by_run[sha, trial]) > 1:
            reason = "inconsistent_run_energy"
        elif len(change_by_pair[ids]) > 1:
            reason = "conflicting_change_for_same_run_pair"
        elif (*ids, identity) in seen:
            reason = "duplicate_pair"
        else:
            seen.add((*ids, identity))
            usable.append(pair)
            continue
        excluded.append({"index": index, "field": pair["field"], "reason": reason, "source": pair["source"]})
    return usable, sorted(excluded, key=lambda r: r["index"])


def _related(left, right):
    return (left == right or left.startswith(right + ".") or right.startswith(left + ".")
            or left.startswith(right + "[") or right.startswith(left + "["))


def _unique(rows):
    return list({_canonical(row): row for row in rows}.values())


def _impact(pairs):
    if not pairs:
        return None
    by_control = defaultdict(list)
    for row in pairs:
        by_control[row["control_sha256"]].append(row)
    groups = []
    for control, records in sorted(by_control.items()):
        ordered = sorted(records, key=lambda r: (-abs(r["delta_kwh"]), r["baseline_id"], r["trial_id"], r["field"]))
        values = [r["delta_kwh"] for r in ordered]
        directions = sorted({"increase" if v > 0 else "decrease" if v < 0 else "unchanged" for v in values})
        groups.append({"control_sha256": control, "pairs": ordered, "observed_directions": directions})
    maximum = max(abs(pair["delta_kwh"]) for pair in pairs)
    return {"basis": "caller_verified_native_pairs", "max_observed_absolute_delta_kwh": maximum,
            "control_groups": groups, "pair_count": len(pairs)}


def _rank(row):
    impact = row["impact"] or {}
    magnitude = impact.get("max_observed_absolute_delta_kwh", 0)
    strength = min(_SEVERITY[kind] for kind in row["kinds"])
    diagnostic = {"critical": 0, "high": 1, "medium": 2, "info": 3}
    signal = min((diagnostic.get(ref.get("severity"), 4) for ref in row["sources"]), default=4)
    return (not row["blocking"], not bool(magnitude), -magnitude, strength, signal, row["field"].casefold(), row["field"])


def rank_gaps(spec: dict, result: dict, comparisons: list[dict]) -> dict:
    """Rank evidence gaps and supplied verified single-variable native pair deltas.

    The caller attests native verification and that control_sha256 names the same
    fixed inputs within a pair. This function checks the supplied record structure
    and consistency without reading project files or calling the simulator.
    """
    if not isinstance(spec, dict) or not isinstance(result, dict) or not isinstance(comparisons, list):
        raise TypeError("rank_gaps requires spec and result dictionaries and a comparisons list")
    if (spec.get("zones") or spec.get("sensitivity") or spec.get("variant_policy") == "independent"
            or any(result.get(key) for key in _GROUPED_RESULT)):
        raise ValueError("rank_gaps requires the verbose result for one project/variant, without a sensitivity aggregate")

    issues = defaultdict(dict)

    def add(field, kind, message, reference, *, grade=None, action="", fallback=False):
        key = (kind, " ".join(message.split()).casefold())
        row = issues[field].setdefault(key, {"kind": kind, "message": message, "sources": [], "fallback": fallback})
        row["fallback"] &= fallback
        row["sources"].append(reference)
        if grade:
            row["source_grade"] = grade
        if action:
            row["requested_action"] = action

    facts, prefix, evidence = reports(result)
    locks, evidence_refs = inspect_sources(spec, facts, prefix, add)
    inspect_runtime(spec, result, facts, prefix, evidence, add)
    for i, item in enumerate(sequence(facts.get("group_briefs"))):
        group = mapping(item)
        name = label(group.get("group"), str(i))
        group_path = f"{prefix}.group_briefs[{i}]"
        def add_scoped(field, *args, **kwargs):
            add(f"design_sources.group[{name}]/{field}", *args, **kwargs)

        group_locks, refs = inspect_sources({}, group, group_path, add_scoped, source_assets=sequence(facts.get("sources")))
        inspect_messages(group, group_path, "design_sources", add_scoped, blocks=True)
        locks.update({f"design_sources.group[{name}]/{key}": value for key, value in group_locks.items()})
        evidence_refs.update({f"design_sources.group[{name}]/{key}": value for key, value in refs.items()})
    paired, excluded = _pairs(comparisons)
    by_field = defaultdict(list)
    for pair in paired:
        field = pair["field_key"]
        by_field[field].append(pair)
        add(field, "comparison", "同条件的单变量原生仿真已提供可比较的配对结果。", pair["source"])
    for invalid in excluded:
        if invalid["reason"] != "duplicate_pair":
            add("comparisons", "missing", "部分原生对照缺少可核验的配对条件或记录相互冲突。",
                invalid["source"] | {"reason": invalid["reason"], "field": invalid["field"]})
    if result.get("dry_run") is True and result.get("execution_preflight_complete") is False and result.get("status") in {"ready", "ready_for_weather"}:
        add(label(result.get("pending_stage"), "simulation"), "missing", "预检完成了可执行的部分，仍需该待执行阶段的原始结果。",
            source("result.execution_preflight_complete", pending_stage=result.get("pending_stage")))
    if not facts and not evidence and not result.get("status") and not result.get("issues"):
        add("simulation", "missing", "未提供可识别的单项目预检或运行证据。", source("result"))
    concrete_blocker = any(item["kind"] == "blocker" and not item["fallback"] for detail in issues.values() for item in detail.values())
    gaps = []
    for field, detail in issues.items():
        entries = [{k: v for k, v in item.items() if k != "fallback"} for item in detail.values()
                   if not (concrete_blocker and item["fallback"])]
        if not entries:
            continue
        active = {item["kind"] for item in entries}
        entries.sort(key=lambda row: (_SEVERITY[row["kind"]], row["message"]))
        related_locks = [claim | {"field": name, "relation": "exact_field" if field == name else "related_field"}
                         for name, claims in sorted(locks.items()) if _related(name, field) for claim in claims]
        provenance = [ref for name, refs in sorted(evidence_refs.items()) if _related(field, name) for ref in refs]
        sources = _unique([*(ref for item in entries for ref in item["sources"]), *provenance,
                           *(claim["source"] for claim in related_locks)])
        need, boundary = material(field, sources)
        if by_field.get(field):
            boundary += " 对照仅反映列出的控制组及改值，属于原生仿真结果。"
        if related_locks:
            boundary += " 项目已声明或采信的值仍有效，差值用于调查，变更需单独确认。"
        only_measured = active == {"comparison"}
        levels = [_LEVEL[k] for k in sorted(active, key=_SEVERITY.__getitem__)]
        gaps.append({"field": field, "blocking": "blocker" in active,
                     "kinds": sorted(active, key=_SEVERITY.__getitem__),
                     "evidence_level": "verified_native_pair" if field in by_field else levels[0],
                     "evidence_levels": levels, "findings": entries, "sources": sources,
                     "required_evidence": [] if only_measured else [need],
                     "evidence_to_apply_trial": [need] if only_measured else [], "scope_boundary": boundary,
                     "locked_inputs": _unique(related_locks), "impact": _impact(by_field[field])})
    gaps.sort(key=_rank)
    for order, row in enumerate(gaps, 1):
        row["rank"] = order
    return {"status": "ranked", "workflow_status": result.get("status"), "stage": result.get("stage"),
            "ranking_basis": ["workflow_blockers", "largest_absolute_verified_pair_delta_kwh", "strength_and_severity_of_gap"],
            "gaps": gaps, "locked_inputs": {field: _unique(claims) for field, claims in sorted(locks.items())},
            "comparisons": {"supplied": len(comparisons), "usable": len(paired), "excluded": excluded,
                            "verification_basis": "caller_attestation_with_record_consistency_checks"},
            "boundaries": ["排序限一个设计项目。跨控制组仅按已报差值的绝对量级排列，各组结果分别保留。",
                           "已核验配对反映原生仿真的单次对照，适用范围是列明的控制条件和变更值。",
                           "资料缺项、告警和建模默认值只代表其来源状态。无合格配对时 impact 保持为空。"]}
