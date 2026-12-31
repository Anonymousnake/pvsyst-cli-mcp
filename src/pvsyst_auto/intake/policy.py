"""Compare measurements in like contexts and preserve physical or commercial conflicts."""

from collections import defaultdict

from .. import domain
from ..domain.evidence import SETTLEMENT_FIELDS, equivalent


_PHYSICAL = ("launch", "compare", "recommend", "construct", "quote")
_COMMERCIAL = ("compare", "recommend", "quote")


def _conflicts(facts):
    yield from domain.grid_conflicts(facts)
    groups = defaultdict(list)
    for fact in facts:
        if fact.field not in ("approved_capacity", "controller_limit", "export_limit"):
            groups[fact.context].append(fact)
    for group in groups.values():
        if len(group) < 2 or equivalent(group):
            continue
        first = group[0]
        ids = tuple(sorted(f.fact_id for f in group))
        key = domain.fingerprint("intake.conflict", ids)
        if first.field in SETTLEMENT_FIELDS:
            code, actions = "commercial_dispute", _COMMERCIAL
        elif first.condition == "installed":
            code, actions = "installed_contradiction", _PHYSICAL
        else:
            code, actions = "safety", _PHYSICAL
        yield domain.ConflictRecord(key, code, ids, actions, f"Reconcile conflicting {first.field} values.")


def _overlaps(left, right):
    return (left.account == right.account and left.direction == right.direction
            and (left.day_type == right.day_type or "all" in (left.day_type, right.day_type))
            and (not left.months or not right.months or not set(left.months).isdisjoint(right.months))
            and max(left.start_minute, right.start_minute) < min(left.end_minute, right.end_minute))


def _tariff_holds(tariffs):
    for index, (source, band) in enumerate(tariffs):
        for other_source, other in tariffs[:index]:
            if _overlaps(band, other) and (band.currency, band.rate) != (other.currency, other.rate):
                yield domain.Hold("commercial_dispute", band.account, "commercial", _COMMERCIAL,
                                  tuple(sorted({source, other_source})), "Reconcile overlapping tariff rates or currencies.")


def resolve(scope, purpose, sources, facts, documents, gaps, tariffs):
    conflicts = tuple(_conflicts(facts))
    contested = {key for item in conflicts for key in item.candidate_ids}
    resolved = tuple(item.fact_id for item in facts if item.fact_id not in contested)
    holds = []
    for item in conflicts:
        level = "commercial" if item.code == "commercial_dispute" else "project"
        holds.append(domain.Hold(item.code, item.conflict_id, level, item.affected_actions,
                                 item.candidate_ids, item.remedy))
    for gap in gaps:
        if gap.blocks_launch:
            holds.append(domain.Hold("missing_coverage", gap.locator, "project", _PHYSICAL,
                                     (gap.source_id,), gap.detail))
    holds.extend(_tariff_holds(tariffs))
    return domain.EvidenceLedger(sources, facts, purpose, scope, resolved, domain.HoldSet(tuple(holds)),
                                 conflicts=conflicts, extraction_gaps=gaps, documents=documents,
                                 tariffs=tuple(band for _, band in tariffs))
