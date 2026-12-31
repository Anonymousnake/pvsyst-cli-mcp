"""The typed study orchestration boundary."""

from calendar import isleap
from dataclasses import fields, replace
from datetime import datetime, timedelta
from fractions import Fraction
from hashlib import sha256
from io import BytesIO
import json
from types import MappingProxyType
from typing import get_args
from zipfile import ZipFile

from . import decision, domain
from .decision import commercial, economics
from .delivery.archive import build_archive
from .delivery.integrity import verify_archive
from .intake.claims import binding_hint
from .intake.packet import (
    Document, Inspection, Station, apply_review, bind_submission, inspect_documents, reconstruct_inspection,
)
from .intake.weather import extract_load
from .modeling import project
from .modeling.project import _HardInfeasible, approval, placement, refresh_plan_with_review, solve
from .native.session import NativeProvider, compile_native_plan, decode_component
from .verify import (
    approved_options, check_approval, check_budget, check_documents, check_grid_authority, check_launch_authority,
    combined_policy, component_kind, component_matches, component_pair, document_holds as cited_restrictions,
    grid_energy, inspection_policy, loss_terms, model_geometry, owner_grants, parent_charges, project_context, schedule_for,
    verify_study as audit_study,
)


def evidence_policy(packet):
    names = approved_options(packet)
    owner = approved_owner(packet)
    return names, domain.fingerprint("evidence-policy", packet.evidence_id, names) if names and owner else None


def approved_owner(packet):
    owners = [item for item in packet.ledger.facts if item.field == "authorization" and item.condition == "approved"
              and item.applicability == packet.scope]
    if len({item.normalized for item in owners}) == 1:
        return min(item.fact_id for item in owners)
    return None


def document_only(packet):
    if any(grant.start_limit == 0 for grant in packet.ledger.active_grants):
        return True
    return any(item.field == "start_limit" and item.normalized == 0 and item.applicability == packet.scope
               for item in packet.ledger.facts)


def document_review(packet, authority_id, budget):
    domain.require(type(budget) is int and budget >= 0, "supply a nonnegative integer start budget")
    if budget and not document_only(packet):
        return None
    holds = cited_restrictions(packet)
    reasons = ["document_only"]
    reasons.extend(hold.code + ": " + hold.remedy for hold in holds.holds)
    if not any(item.fact_id == authority_id and item.field == "authorization" and item.condition == "approved"
               and item.applicability == packet.scope
               for item in packet.ledger.facts):
        reasons.append("Cite a signed owner instruction for this project.")
    return domain.Withheld(tuple(dict.fromkeys(reasons)))


_USES = get_args(domain.Use)
_COMMERCIAL = ("compare", "recommend", "quote")


def _claim_hint(field):
    if field in ("authorization", "candidate", "start_limit", "reference_candidate", "objective"):
        name = {"authorization": "purpose, disposition, uses", "candidate": "candidates"}.get(field, field)
        return f"kind=grant ({name})"
    if field in ("approved_capacity", "export_limit", "controller_limit"):
        return f"kind=grid (field={field}, meter, direction, value, unit)"
    if field == "tariff":
        return "kind=band (account, direction, currency, rate)"
    return binding_hint(field)


def _annual_weather(series, station):
    """WeatherSeries already guarantees a contiguous axis. Check its local start and duration."""
    cadence = series.cadence_seconds
    if cadence not in (300, 600, 900, 1800, 3600) or station and station.cadence_seconds != cadence:
        return False
    try:
        first = datetime(1970, 1, 1) + timedelta(seconds=series.timestamps_utc[0])
        start = datetime(first.year + (first.month == 12), 1, 1)
    except (OverflowError, ValueError):
        return False
    offset = (start - first).total_seconds() / 60
    if not offset.is_integer() or not -720 <= offset <= 840 or station and station.offset != offset:
        return False
    leap = isleap(start.year)
    if leap and station and station.calendar == "no_leap":
        return False
    return len(series.timestamps_utc) * cadence == (8784 if leap else 8760) * 3600


class _InputChecklist:
    """Accumulate independent questions without changing the ledger or its holds."""

    def __init__(self, packet, purpose):
        self.packet = packet
        self.requested_purpose = purpose
        self.purpose = purpose or (packet.ledger.purpose if packet else "design")
        self.decoded = packet.decoded if packet else ()
        self.scope = packet.scope if packet else None
        self.rows = {}
        self.resolved = set(packet.ledger.resolved_ids) if packet else set()
        facts = packet.ledger.facts if packet else ()
        self.facts = tuple(f for f in facts if f.fact_id in self.resolved and f.applicability == self.scope)

    def add(self, key, ask, category="fact", *, uses=("launch",), candidate=None, subject=None, bind=()):
        identity = key, candidate or "", subject or "", category
        if identity in self.rows:
            row = self.rows[identity]
            uses = (*row["required_for"], *uses)
        else:
            fields = bind or ((key,) if key in domain.FIELD_SPECS else ())
            if fields:
                ask += " " + ", ".join(map(_claim_hint, fields)) + "."
            row = dict(key=key, category=category, ask_user=ask)
            if candidate:
                row["candidate_id"] = candidate
            if subject:
                row["subject"] = subject
            self.rows[identity] = row
        row["required_for"] = tuple(use for use in _USES if use in uses)

    def documents(self):
        packet = self.packet
        if packet.intake_state == "needs_binding" or len(packet.spans) != len(packet.blocks):
            self.add("document_binding", "Bind cited claims and classify the remaining passages.", "document")
        for gap in packet.extraction_gaps:
            self.add("extraction_gap", "Provide a readable copy of the excluded material.", "extraction_gap",
                     subject=f"{gap.source_id} {gap.locator}", uses=_USES if gap.blocks_launch else ("quote",))
        for span in packet.dispositions:
            if span.kind == "unresolved":
                block = packet.blocks[span.block_id - 1]
                self.add("coverage_incomplete", "Resolve this passage and cite the supporting evidence.", "document",
                         subject=f"{block.source_id} block {span.block_id}", uses=_USES)
        citations = {f.fact_id: f"{f.source_id} {f.field}" for f in packet.ledger.facts}
        for conflict in packet.conflicts:
            if conflict.code != "equivalent":
                refs = sorted({citations.get(key, key) for key in conflict.candidate_ids})
                self.add(conflict.code, "Reconcile the cited values with the issuing authorities.", "conflict",
                         subject=", ".join(refs), uses=conflict.affected_actions)
        claims = {claim.claim_id: claim.body for claim in packet.bound_claims}
        for item in packet.typed_diagnostics:
            if item.code in ("unsigned_instrument", "scope_mismatch", "incompatible_units", "review_dispute"):
                body = claims.get(item.subject)
                fields = (body.field,) if isinstance(body, domain.CandidateFact) else ()
                self.add(item.code, "Correct the cited claim and obtain the applicable signed evidence.", "authority",
                         subject=item.subject, uses=item.prohibited_uses or ("launch",), bind=fields)

    def station_series(self):
        if not self.packet or self.packet.station is None:
            keys = ("site", "latitude", "longitude", "elevation_m", "utc_offset_minutes", "calendar", "cadence_seconds")
            missing = tuple(k for k in keys if len({f.normalized for f in self.facts if f.field == k}) != 1)
            self.add("station", "Supply Station.json or bind the missing station fields.", "document", bind=missing)
        weather = [d.series for d in self.decoded if isinstance(d.series, domain.WeatherSeries)]
        loads = [d.series for d in self.decoded if isinstance(d.series, domain.LoadSeries)]
        if len(weather) != 1 or not _annual_weather(weather[0], self.packet.station):
            self.add("weather", "Supply a full year of weather at the station cadence from local January 1 midnight.",
                     "document")
        if len(loads) > 1 or (loads and len(weather) == 1 and loads[0].timestamps_utc != weather[0].timestamps_utc):
            self.add("load", "Align a single load series with the weather timestamps.", "document")

    def components(self, names):
        for kind, role, key in (("PAN", "module", "module_pan"), ("OND", "inverter", "inverter_ond")):
            inventory = [d.component for d in self.decoded if d.component and d.component.kind == kind]
            if not inventory:
                self.add(key, f"Supply a decodable {kind} file for the selected {role}.", "document")
                continue
            for name in names:
                try:
                    matches = component_matches(self.packet, inventory, name, kind, role, self.purpose)
                except ValueError:
                    matches = {}
                if len(matches) != 1:
                    ambiguous = len({item.sha256 for item in inventory}) > 1
                    self.add(key, f"Identify one matching {kind} model and digest for the {role}.",
                             "conflict" if ambiguous else "document", candidate=name, bind=("equipment",))

    def candidates(self, comparison, requested):
        names = {f.normalized for f in self.facts if f.field == "candidate"}
        if self.purpose == "as_built":
            names.clear()
        if comparison:
            requested = requested or ()
            if not names and len(requested) == len(set(requested)) >= 2 and all(
                    len(key) == 64 and set(key) <= set("0123456789abcdef") for key in requested):
                return (None,), len(requested)
            if len(names) < 2 or requested and sorted(requested) != sorted(names):
                self.add("candidate", "Supply the complete signed comparison candidate set.", "authority",
                         uses=("compare",))
        return tuple(sorted(names)) or (None,), max(1, len(names))

    def authority(self, names, authority_id, comparison, grants):
        owners = {f.fact_id for f in self.facts if f.field == "authorization" and f.condition == "approved"
                  and f.normalized == self.purpose}
        uses = ("launch", "compare") if comparison else ("launch",)
        if not owners or not grants:
            self.add("owner_grant", "Supply a signed, issued owner grant for this project and purpose.", "authority",
                     uses=uses, bind=("authorization",))
            return
        if authority_id is not None and authority_id not in owners:
            self.add("owner_grant", "Cite the approved owner authorization fact ID for this project.", "authority",
                     uses=uses, bind=("authorization",))
        self.granted_uses(grants, names, uses)

    def granted_uses(self, grants, names, uses):
        for name in names:
            allowed = {use for grant in grants if not grant.candidates or (name or "field") in grant.candidates
                       for use in grant.granted_uses}
            missing = tuple(use for use in uses if use not in allowed)
            if missing:
                self.add("owner_grant", "Obtain explicit owner approval for the requested uses.", "authority",
                         uses=missing, candidate=name, bind=("authorization",))

    def start_allowance(self, budget, parent, comparison, count, grants):
        limits = {g.start_limit for g in grants if g.start_limit is not None}
        prior = parent_charges(parent)
        if budget is not None and comparison:
            budget += prior
        if len(limits) > 1 or 0 in limits or (budget is not None and limits and budget > min(limits)):
            self.add("start_budget", "Reconcile the inclusive budget with the signed start limit.", "authority",
                     bind=("start_limit",))
        if budget is not None:
            limits.add(budget)
            if budget <= prior:
                self.add("start_budget", "Authorize a start budget beyond charged parent attempts.", "authority")
        if comparison and limits and min(limits) < prior + count:
            self.add("start_budget", "Allow enough starts to verify the full candidate set.", "authority",
                     uses=("compare", "recommend"))

    def register_planes(self, name, parent):
        installed = self.purpose == "as_built"
        registers = [d for d in self.decoded if d.register]
        if self.purpose == "revision" and not any(d.document.kind != "installed" for d in registers):
            if not parent:
                return set()
            topology = parent.execution.model.spec.wiring.topology
        elif self.requested_purpose is None and registers:
            return {run.plane_id for d in registers for run in d.register[0].strings}
        elif self.packet:
            try:
                topology, _ = self.packet.register(installed, candidate_id=name)
            except ValueError:
                topology = None
        else:
            topology = None
        if topology:
            return {run.plane_id for run in topology.strings}
        kind = "installed" if installed else "proposed"
        self.add("wiring", f"Supply one {kind} circuit register with string, plane and MPPT assignments.",
                 "document", candidate=name)
        return set()

    def physical(self, family, name, parent):
        if not self.fact("total_quantity", name, self.scope):
            self.add("total_quantity", "Bind the total module count for the project.", candidate=name)
        if not any(self.fact(k, name, self.scope) for k in ("approved_capacity", "export_limit")):
            self.add("grid_permit", "Cite either utility capacity approval or the approved export limit.", "authority",
                     candidate=name, bind=("approved_capacity", "export_limit"))
        planes = self.register_planes(name, parent)
        if self.packet and (not planes or self.purpose != "revision"):
            planes.update(f.applicability for f in project._facts(self.packet.ledger, "geometry", name))
        surveys = {plane: self.fact("geometry", name, plane) for plane in sorted(planes) or (None,)}
        for plane, geometry in surveys.items():
            actual = project._decode_geometry(geometry).family if geometry else None
            if family and actual and family != actual:
                self.add("geometry", f"Reconcile the {actual} survey with the requested {family} family.",
                         "physical_fit", candidate=name, subject=plane)
            self.survey(family or actual, name, plane, geometry, len(planes) > 1)

    def fact(self, field, name, subject, revision=None):
        if self.packet:
            try:
                fact = project._fact(self.packet.ledger, field, name, subject, optional=True, revision=revision)
            except ValueError:
                return None
            if fact and fact.fact_id in self.resolved and (not revision or fact.revision == revision):
                return fact
        return None

    def survey(self, family, name, plane, geometry, multiple):
        if not geometry:
            keys = ", ".join(f.name for f in fields(project.Field))
            self.add("geometry", f"Bind the survey as a JSON object containing {keys}.", candidate=name, subject=plane)
        if multiple and not self.fact("plane_origin", name, plane):
            self.add("plane_origin", "Bind the plane origin in the common site coordinates.", candidate=name,
                     subject=plane)
        if family == "ci_roof":
            revision = geometry.revision if geometry else None
            section = self.fact("roof_section", name, plane, revision)
            study = self.fact("study_only_authority", name, plane, revision)
            if not section and not (study and study.fact_id in self.packet.ledger.authority_ids):
                self.add("roof_authority", "Cite a section or study-only approval for this roof plane and revision.",
                         "authority", candidate=name, subject=plane, bind=("roof_section", "study_only_authority"))

    def objectives(self, names, grants):
        goals = {f.normalized for f in self.facts if f.field == "objective"}
        goals.update(g.objective for g in grants if g.objective is not None)
        if names != (None,) and (len(goals) != 1 or not goals <= {"E_Grid", "year1_revenue", "incremental_npv"}):
            self.add("objective", "Bind one approved objective for the signed options: E_Grid, year1_revenue "
                     "or incremental_npv.", uses=("compare", "recommend"))
        if goals.intersection(("year1_revenue", "incremental_npv")):
            currencies = self.settlement()
            if "incremental_npv" in goals:
                self.investment(names, currencies)

    def settlement(self):
        tariffs = self.packet.ledger.tariffs
        accounts = {band.account.casefold() for band in tariffs}
        currencies = {band.currency for band in tariffs}
        axes = set()
        for field, expected in commercial.SETTLEMENT_CLAUSES:
            facts = [f for f in self.facts if f.field == field]
            axes.update(f.context[-1] for f in facts)
            if {f.normalized for f in facts} != {expected}:
                self.add(field, f"Bind {field}={expected} for the same account and period.", uses=_COMMERCIAL)
        if len(accounts) != 1 or len(axes) > 1 or any(account not in accounts for account, _ in axes):
            self.add("tariff", "Supply tariff bands for one matching settlement account and period.", uses=_COMMERCIAL)
        if len(currencies) > 1:
            self.add("currency", "Reconcile the tariff bands in one currency.", uses=_COMMERCIAL)
        for direction in ("import", "export"):
            try:
                commercial.directional_rates(tariffs, direction)
            except ValueError:
                self.add(direction + "_rate", f"Cover every settlement hour with unambiguous {direction} bands.",
                         bind=("tariff",), uses=_COMMERCIAL)
        return currencies

    def investment_terms(self, names):
        refs = {f.normalized for f in self.facts if f.field == "reference_candidate"}
        reference = next(iter(refs)) if len(refs) == 1 and refs.issubset(names) else None
        if reference is None:
            self.add("reference_candidate", "Identify the signed reference candidate.", "authority", uses=_COMMERCIAL)
        terms = {name: {} for name in names}
        shared = {}
        for fact in self.facts:
            if fact.field not in economics._SHARED + economics._OFFER:
                continue
            try:
                name = economics.investment_column(fact, self.packet.scope, names)
            except ValueError:
                self.add(fact.field, "Correct the project or candidate scope.", uses=_COMMERCIAL)
                continue
            target = shared if name is None else terms[name]
            if target.setdefault(fact.field, fact.normalized) != fact.normalized:
                self.add(fact.field, "Reconcile the cited commercial values.", "conflict", uses=_COMMERCIAL,
                         candidate=name)
        for field in economics._SHARED:
            if field not in shared:
                self.add(field, "Bind the owner's project-wide investment assumption.", uses=_COMMERCIAL)
        return reference, shared, terms

    def investment(self, names, currencies):
        reference, shared, terms = self.investment_terms(names)
        base = shared | terms[reference] if reference else {}
        for name, specific in terms.items():
            for field in sorted(shared.keys() & specific.keys()):
                if shared[field] != specific[field]:
                    self.add(field, "Reconcile the project and candidate terms.", "conflict", candidate=name,
                             uses=_COMMERCIAL)
            self.offer(name, shared | specific, base, bool(reference and name == reference), currencies)

    def costs(self, terms, base, reference, context):
        costs = (("capital_cost", "incremental_cost"), ("annual_opex", "incremental_opex"))
        if not any(field in terms for pair in costs for field in pair):
            self.add("offer", "Supply a firm dated offer for this candidate.", "document", **context)
        for whole, delta in costs:
            baseline = None if reference else base.get(whole, base.get(delta))
            if not reference and baseline is None and delta in terms:
                # Missing reference terms are reported on the reference itself.
                continue
            if baseline is not None:
                baseline = Fraction(str(baseline))
            try:
                economics._whole_amount(terms, whole, delta, 1, baseline, baseline_is_whole=whole in base)
            except ValueError:
                self.add(whole, "Bind the full amount or a supported delta against the reference.",
                         bind=(whole, delta), **context)

    def offer(self, name, terms, base, reference, currencies):
        context = dict(candidate=name, uses=_COMMERCIAL)
        self.costs(terms, base, reference, context)
        retained = reference and terms.get("capital_cost", terms.get("incremental_cost")) == 0
        free = retained and terms.get("annual_opex", terms.get("incremental_opex")) == 0
        currency = terms.get("currency")
        if (not currency and not free) or (currency and currencies and currency not in currencies):
            self.add("currency", "Match the offer currency to the tariff.", **context)
        if "degradation" not in terms:
            self.add("degradation", "Bind the annual degradation fraction.", **context)
        if retained and not any(field in terms for field in economics._QUOTE_VALIDITY):
            return
        self.quote_validity(terms, context)

    def quote_validity(self, terms, context):
        if terms.get("offer_status") != "firm":
            self.add("offer_status", 'Obtain an offer with offer_status="firm".', **context)
        for field in ("issue_date", "valid_until"):
            if field not in terms:
                self.add(field, "Cite the offer validity dates.", **context)
        if "valuation_date" in terms and all(k in terms for k in economics._REQUIRED_QUOTE):
            try:
                economics._validate_quote(terms, economics._date(terms["valuation_date"], "valuation_date"))
            except ValueError:
                self.add("offer", "Obtain a firm offer effective on the valuation date.", "document", **context)


def collect_missing_inputs(
    packet=None, *,
    family=None,
    purpose=None,
    comparison=False,
    candidate_ids=(),
    authority_id=None,
    budget=None,
    parent=None,
    feasible_count: int | None = None,
) -> tuple[dict[str, object], ...]:
    """Report outstanding evidence by use without authorizing, solving or spending a start."""
    check = _InputChecklist(packet, purpose)
    if packet:
        check.documents()
    else:
        check.add("study_scope", "Specify the project, plant family, study purpose and objective.")
        if comparison:
            check.add("objective", "Choose E_Grid, year1_revenue or incremental_npv. For financial comparisons, "
                      "supply applicable tariffs and investment terms.", "authority", uses=("compare", "recommend"))
    options, count = check.candidates(comparison, candidate_ids)
    grants = owner_grants(packet.ledger, check.purpose) if packet else ()
    if not parent and (check.purpose == "revision" or any(g.loss_channel for g in grants)):
        check.add("verified_parent", "Supply the verified parent run for the requested study.", "document")
    comparison = comparison or len(options) > 1
    check.authority(options, authority_id, comparison, grants)
    check.start_allowance(budget, parent, comparison, count if feasible_count is None else feasible_count, grants)
    check.station_series()
    check.components(options)
    for name in options:
        check.physical(family, name, parent)
    check.objectives(options, grants)
    return tuple(check.rows[key] for key in sorted(check.rows))


class StudyService:
    """Coordinate source-bound studies without importing product surfaces."""

    def __init__(self, provider: NativeProvider, sessions, *, extensions=None):
        domain.require(provider is not None and callable(sessions), "provider and session factory required")
        self.provider = provider
        self.sessions = sessions
        self.extensions = MappingProxyType(dict(extensions or {}))
        self._inspections = {}
        self._trusted_reviews: dict[str, domain.ReviewAttestation] = {}
        self._components = {}
        self._stations = {}
        self._inputs = {}
        self._plans = {}
        self._receipts = {}
        self._adjudications = {}
        self._assets = {}
        self._repricing = {}
        self._verified_results = {}
        self._jobs = {}
        self._unchanged = set()

    def inspect(self, scope: str, documents: tuple[Document, ...], *, evidence_id: str | None = None):
        inspection = inspect_documents(scope, documents)
        if evidence_id is not None:
            domain.require(inspection.evidence_id == evidence_id, "stale source evidence")
        prior = self._inspections.get(inspection.evidence_id)
        if prior is not None:
            domain.require(prior.documents == inspection.documents, "evidence ID payload mismatch")
            return prior
        self._inspections[inspection.evidence_id] = inspection
        return inspection

    @property
    def trusted_reviews(self) -> tuple[domain.ReviewAttestation, ...]:
        return tuple(self._trusted_reviews.values())

    def bind_inspection(self, inspection, submission, *, provenance="operator_interpreted") -> Inspection:
        prior = self._inspection(inspection)
        updated = bind_submission(prior, submission, provenance=provenance)
        self._inspections[updated.evidence_id] = updated
        return updated

    def review_inspection(self, inspection, review, *, trusted=False, reviewer_id="untrusted-caller") -> Inspection:
        prior = self._inspection(inspection)
        updated = apply_review(prior, review, trusted=trusted, reviewer_id=reviewer_id)
        self._inspections[updated.evidence_id] = updated
        if trusted:
            self.register_trusted_review(updated.reviews[-1])
        return updated

    def register_trusted_review(self, attestation):
        domain.require(type(attestation) is domain.ReviewAttestation and attestation.trusted,
                       "expected a host-authenticated attestation")
        prior = self._trusted_reviews.setdefault(attestation.review_id, attestation)
        domain.require(prior == attestation, "conflicting trusted review")

    def restore_review(self, inspection, review, *, reviewer_id=None):
        if reviewer_id is None:
            return self.review_inspection(inspection, review)
        updated = apply_review(inspection, review, trusted=True, reviewer_id=reviewer_id)
        domain.require(updated.reviews[-1] in self.trusted_reviews, "review_untrusted")
        self._inspections[updated.evidence_id] = updated
        return updated

    def reviewed_plan(self, plan, reviewed_inspection):
        reviewed = self._inspection(reviewed_inspection)
        return refresh_plan_with_review(plan, reviewed.ledger, reviewed_uses=reviewed.reviewed_uses,
                                        accountable_uses=reviewed.accountable_uses)

    def re_adjudicate_after_review(self, reference, reviewed_inspection) -> domain.Adjudication | domain.StudyArtifact:
        prior = self._adjudication(reference)
        reviewed = self._inspection(reviewed_inspection)
        plan = self.reviewed_plan(prior.plan, reviewed)
        packet_load = None if prior in self._repricing else reviewed.optional_load()
        upgraded = decision.re_adjudicate_with_review(prior, plan, load=packet_load)
        self._remember_plan(plan)
        self._adjudications[plan.plan_sha256] = upgraded
        if prior in self._repricing:
            self._repricing[upgraded] = self._repricing[prior]
        if not isinstance(reference, domain.StudyArtifact):
            return upgraded
        request = replace(reference.request, evidence_id=reviewed.evidence_id)
        evidence = reviewed.assets()
        assets = tuple(replace(item, sha256=sha256(evidence[item.name]).hexdigest())
                       if item.name in evidence else item for item in reference.assets)
        result = domain.StudyArtifact(request, plan.plan_sha256, upgraded, assets)
        if reference.study_id in self._assets:
            self._assets[result.study_id] = self._assets[reference.study_id] | evidence
        return result

    def prepare_component(self, data: bytes | Document, *, kind: str | None = None):
        payload, selected_kind = self._component_input(data, kind)
        snapshot = decode_component(payload, kind=selected_kind)
        self._components[snapshot.sha256] = payload
        return snapshot

    def component_inventory(self, packet):
        snapshots = (self.prepare_component(item) for item in packet.documents if component_kind(item))
        return tuple({item.sha256: item for item in snapshots}.values())

    _pair = staticmethod(component_pair)

    def plan_evidence(self, packet, *, authority_id, purpose, budget, parent=None, comparison=False, family=None,
                      changes=None):
        packet = self._inspection(packet)
        if review := document_review(packet, authority_id, budget):
            return review
        check_documents(packet)
        names = approved_options(packet, purpose=purpose)
        domain.require(comparison or len(names) <= 1, "preview the full signed set with plan-comparison")
        domain.require(not comparison or len(names) >= 2, "provide all signed comparison options")
        inclusive = budget + parent_charges(parent) if comparison else budget
        check_budget(packet, inclusive)
        if inclusive > parent_charges(parent):
            check_launch_authority(packet, purpose, names or ("field",), inclusive)
        loss, basis = loss_terms(packet, authority_id, parent, purpose=purpose)
        inventory = self.component_inventory(packet)
        choices = tuple((name, self._pair(packet, inventory, name, purpose=purpose)) for name in names or (None,))
        plans = self._build_plans(packet, choices, None, purpose=purpose, budget=inclusive, mapped_wind=None,
                                  loss_channel=loss, basis=basis, parent=parent, authority_id=authority_id,
                                  family=family, changes=changes)
        if comparison:
            return self.plan_comparison(plans, baseline=parent, budget=budget)
        return plans[0]

    def prepare_weather(self, station, data):
        site = domain.decode_value(Station, json.loads(station))
        return self.prepare_series(data, utc_offset_minutes=site.offset), site.offset

    def prepare_load(self, data, weather, *, utc_offset_minutes):
        load = extract_load(data, utc_offset_minutes=utc_offset_minutes, cadence_seconds=weather.cadence_seconds)
        domain.require(load.timestamps_utc == weather.timestamps_utc, "load and weather intervals differ")
        return load

    def prepare_series(self, data, *, utc_offset_minutes: int | None = None, cadence_seconds: int = 3600):
        if type(data) is domain.WeatherSeries:
            return data
        payload = data.data if isinstance(data, Document) else data
        domain.require(type(payload) is bytes and payload, "weather bytes required")
        domain.require(utc_offset_minutes is not None, "weather UTC offset required")
        from .intake.weather import extract_weather
        return extract_weather(payload, utc_offset_minutes=utc_offset_minutes,
                               cadence_seconds=cadence_seconds)

    def plan_design(self, inspection, components, weather=None, *, purpose: str = "design",
                    budget: int = 1, mapped_wind: bool | None = None,
                    loss_channel: str | None = None, zero_loss_comparison_basis=None):
        return self._build_plan(inspection, components, weather, purpose=purpose, budget=budget,
                                mapped_wind=mapped_wind, loss_channel=loss_channel,
                                basis=zero_loss_comparison_basis, parent=None)

    def plan_revision(self, inspection, components, weather=None, *, parent, budget: int = 1,
                      mapped_wind: bool | None = None, loss_channel: str | None = None,
                      zero_loss_comparison_basis=None):
        packet = self._inspection(inspection)
        if review := document_review(packet, approved_owner(packet), budget):
            return review
        baseline = self._receipt_from(parent)
        if loss_channel and baseline.observed_loss(loss_channel).observed_zero and zero_loss_comparison_basis is None:
            return domain.Withheld(("baseline_loss_not_observed",))
        return self._build_plan(inspection, components, weather, purpose="revision", budget=budget,
                                mapped_wind=mapped_wind, loss_channel=loss_channel,
                                basis=zero_loss_comparison_basis, parent=baseline)

    def plan_comparison(self, candidates, *, baseline=None, budget: int | None = None):
        plans = tuple(candidates)
        domain.require(plans and all(type(item) is domain.StudyPlan for item in plans),
                       "comparison requires planned candidates")
        base = plans[0]
        selected_baseline = self._receipt_from(baseline) if baseline is not None else base.baseline
        domain.require(len(plans) >= 2 and all(len(plan.candidates) == 1 and plan.baseline == selected_baseline
                       and plan.authority_id == base.authority_id for plan in plans),
                       "compare distinct single plans with the same authority and verified parent")
        domain.require(len({plan.plan_sha256 for plan in plans}) == len(plans), "duplicate comparison plan")
        packet = self._inspection(base.policy.ledger.evidence_id)
        check_documents(packet)
        names = approved_options(packet)
        if names:
            domain.require(tuple(plan.candidates[0].candidate_id for plan in plans) == names,
                           "compare every signed candidate exactly once")
        else:
            names = tuple(f"candidate-{index}" for index in range(1, len(plans) + 1))
        combined = tuple(domain.CandidatePlan(name, plan.candidates[0].plan)
                         for name, plan in zip(names, plans, strict=True))
        inclusive = base.policy.budget if budget is None else budget + parent_charges(selected_baseline)
        check_budget(packet, inclusive)
        if inclusive > parent_charges(selected_baseline):
            check_launch_authority(packet, base.policy.ledger.purpose, names, inclusive)
        policy = combined_policy(tuple(plan.policy for plan in plans), names, inclusive)
        policy = inspection_policy(policy, packet)
        physical = domain.fingerprint("comparison-request", tuple((item.candidate_id, item.model.model_id)
                                                                   for item in combined), base.authority_id,
                                      selected_baseline.run_id if selected_baseline else None)
        result = decision.prepare_study_plan(physical, policy, combined, base.authority_id, selected_baseline)
        self._remember_plan(result)
        return result

    def run_variant(self, plan, *, plan_sha256: str | None = None, approved_plan_sha256: str | None = None):
        return self.execute_plan(plan, plan_sha256=approved_plan_sha256 or plan_sha256)

    def unchanged_plan(self, study, *, request_id):
        prior = study.adjudication
        domain.require(prior.plan.policy.budget == 1 and not any(
            item.field in ("start_limit", "candidate", "objective") for item in prior.plan.policy.ledger.facts),
                       "budgeted or named work requires a new preview")
        domain.require(prior.plan.baseline is None and len(prior.plan.candidates) == len(prior.receipts) == 1,
                       "only a single saved variant may run directly")
        domain.require(prior.receipts[0].receipt.execution == prior.plan.candidates[0].plan,
                       "saved execution differs from the approved variant")
        identity = domain.fingerprint("unchanged-variant", study.study_id, request_id)
        self._unchanged.add(identity)
        return replace(prior.plan, physical_request_sha256=identity, policy=replace(prior.plan.policy, budget=1))

    def execute_plan(self, plan, *, plan_sha256: str | None = None,
                     approved_plan_sha256: str | None = None, uncertainty: float = 0.0):
        self._approve(plan, approved_plan_sha256 or plan_sha256)
        prior = self._adjudications.get(plan.plan_sha256)
        if prior is not None:
            return prior
        packet = self._inspection(plan.policy.ledger.evidence_id)
        check_approval(packet, plan)
        schedule = schedule_for(plan.policy, packet)
        packet_load = packet.optional_load() if schedule else None
        bindings = ()
        candidates = {item.candidate_id: item for item in plan.candidates}
        while pending := decision.next_candidates(plan, bindings, scores=()):
            bindings += (self._execute_candidate(plan, candidates[pending[0]]),)
        settlement = tuple(decision.settle_columnar_year1(item.receipt, schedule=schedule, load=packet_load)
                           for item in bindings) if schedule else ()
        result = decision.adjudicate(plan, bindings, settlement=settlement, uncertainty=uncertainty, load=packet_load)
        self._adjudications[plan.plan_sha256] = result
        return result

    def get_results(self, reference):
        adjudication = self._adjudication(reference)
        receipts = ([adjudication.plan.baseline] if adjudication.plan.baseline else [])
        receipts.extend(item.receipt for item in adjudication.receipts)
        return tuple(receipt for receipt in receipts if receipt is not None)

    def compiled_inputs(self, execution):
        inputs = self._inputs.get(execution.execution_id)
        domain.require(inputs is not None, "compiled inputs unavailable")
        return dict(inputs)

    def commercial_binding(self, plan):
        packet = self._inspection(plan.policy.ledger.evidence_id)
        schedule = schedule_for(plan.policy, packet)
        return domain.fingerprint("approved-commercial-terms", plan.policy.ledger.ledger_id, schedule).encode()

    def station_offset(self, receipt):
        packet = self._inspection(receipt.execution.model.spec.ledger.evidence_id)
        return packet.site().offset

    def restore_inputs(self, execution, inputs):
        expected = {item.name: item.sha256 for item in execution.dependencies}
        domain.require({name: sha256(data).hexdigest() for name, data in inputs.items()} == expected,
                       "changed native inputs; preview the study again")
        self._inputs[execution.execution_id] = dict(inputs)

    def read_archive(self, archive):
        return verify_archive(archive, trusted_reviews=self.trusted_reviews)

    def verified_parent(self, archive, run_id):
        study = self.read_archive(archive)
        self.verify_study(archive, replay=False)
        matches = [binding.receipt for binding in study.adjudication.receipts if binding.receipt.run_id == run_id]
        domain.require(len(matches) == 1, "select a verified parent receipt from this workspace")
        parent, = matches
        domain.require(parent.execution.model.spec.parent is None, "supply an original parent with complete lineage")
        with ZipFile(BytesIO(archive)) as package:
            self._verified_results[run_id] = package.read(f"runs/{run_id}/native/UserHourly/Intervals.csv")
        return parent

    def reprice_archive(self, archive, tariff, load=None):
        study = self.read_archive(archive)
        self.verify_study(archive, replay=False)
        schedule = domain.decode_value(decision.TariffSchedule, tariff)
        updated = self.reprice(study, schedule, load)
        with ZipFile(BytesIO(archive)) as package:
            assets = {item.name: package.read(item.name) for item in study.assets if item.role != "settlement"}
        assets.update(self._repricing[updated.adjudication])
        return updated, self.export_study(updated, assets=assets)

    def reprice(self, reference, schedule, load=None):
        adjudication = self._adjudication(reference)
        domain.require(len(adjudication.plan.candidates) == len(adjudication.receipts) == 1,
                       "select a single physical receipt for pricing")
        domain.require("settlement" not in adjudication.required_evidence,
                       "a signed commercial objective requires a new evidence preview, not tariff-only repricing")
        settlements = tuple(decision.settle_columnar_year1(binding.receipt, schedule=schedule, load=load)
                            for binding in adjudication.receipts)
        repriced = decision.adjudicate(adjudication.plan, adjudication.receipts,
                                       settlement=settlements, uncertainty=adjudication.uncertainty, load=load)
        terms = schedule.terms_sha256(load)
        files = {"evidence/reprice.json": domain.canonical_bytes(schedule)}
        if load is not None:
            files["evidence/load.json"] = domain.canonical_bytes(load)
        self._repricing[repriced] = files
        artifact = reference if type(reference) is domain.StudyArtifact else None
        if artifact is None:
            self._adjudications[repriced.plan.plan_sha256] = repriced
            return repriced
        request = replace(artifact.request, tariff_sha256=terms,
                          load_sha256=load.source_sha256 if load is not None else None)
        assets = tuple(item for item in artifact.assets if item.role != "settlement")
        assets += tuple(domain.Asset(name, sha256(data).hexdigest(), "settlement") for name, data in files.items())
        updated = domain.StudyArtifact(request, repriced.plan.plan_sha256, repriced, assets)
        self._adjudications[updated.plan_sha256] = repriced
        return updated

    def export_study(self, reference, *, schedule=None, load=None, assets=None):
        artifact = self._artifact(reference, schedule=schedule, load=load)
        bundle = self._asset_bytes(artifact, assets)
        archive = build_archive(artifact, assets=bundle)
        self._assets[artifact.study_id] = bundle
        return archive

    def verify_study(self, reference, *, assets=None, replay=True):
        if type(reference) is bytes:
            artifact, bundle = reference, assets
        else:
            artifact = self._artifact(reference)
            bundle = self._asset_bytes(artifact, assets)
        return audit_study(artifact, assets=bundle, provider=self.provider, sessions=self.sessions,
                           replay=replay, trusted_reviews=self.trusted_reviews)

    def promote_archive(self, archive, plan):
        """Audit the original runs, then reseal only the review-dependent evidence."""
        prior = self.read_archive(archive)
        domain.require(domain.review_lineage_compatible(prior.adjudication.plan, plan),
                       "incompatible review lineage")
        self.verify_study(archive, replay=False)
        upgraded = self.re_adjudicate_after_review(prior, plan.policy.ledger.evidence_id)
        domain.require(upgraded.adjudication.plan == plan, "reviewed approval changed")
        with ZipFile(BytesIO(archive)) as package:
            assets = {item.name: package.read(item.name) for item in prior.assets}
        assets.update(self._inspection(upgraded.request.evidence_id).assets())
        return self.export_study(upgraded, assets=assets)

    def _build_plan(self, inspection, components, weather, *, purpose, budget, mapped_wind,
                    loss_channel, basis, parent):
        inspected = self._inspection(inspection)
        if review := document_review(inspected, approved_owner(inspected), budget):
            return review
        snapshots = tuple(components)
        domain.require(len(snapshots) == 2 and all(type(item) is domain.NativeComponentSnapshot
                                                   for item in snapshots),
                       "provide module and inverter snapshots")
        for snapshot in snapshots:
            originals = [item for item in inspected.documents if component_kind(item) == snapshot.kind
                         and sha256(item.data).hexdigest() == snapshot.sha256]
            domain.require(originals and self.prepare_component(originals[0]) == snapshot,
                           "component differs from the original evidence")
        names = approved_options(inspected, purpose=purpose)
        domain.require(len(names) <= 1, "compare every signed candidate together")
        choices = ((names[0] if names else None, snapshots),)
        plans = self._build_plans(inspected, choices, weather, purpose=purpose, budget=budget,
                                  mapped_wind=mapped_wind, loss_channel=loss_channel, basis=self._basis(basis),
                                  parent=parent, authority_id=None, family=None)
        return plans[0]

    def _preflight(self, inspected, options, preliminary, authority_id, family, changes):
        name = options.get("candidate_id")
        try:
            policy, model, field, owner = solve(inspected.ledger, weather_digest=preliminary, **options)
            domain.require(policy.ledger == inspected.ledger, "planning changed the source ledger")
            domain.require(authority_id is None or authority_id == owner, "wrong owner authorization")
            domain.require(not family or model.spec.family == family, "plant family differs from survey")
            domain.require(inspected.site().site == model.spec.intent.site, "station differs from the approved site")
            if changes is not None:
                domain.require(len(changes) == len(policy.changes) and set(changes) == set(policy.changes),
                               "changes differ from the authorized revision")
            check_grid_authority(inspected, model, name)
            if model.feasible:
                schedule_for(policy, inspected)
                placement(model, field)
            return options, policy, model, owner
        except ValueError as error:
            if name is not None and isinstance(error, _HardInfeasible):
                raise ValueError(f"{name}: {error}; require a documented infeasible model before excluding this option") from error
            raise ValueError(f"{name or 'field'}: {error}") from error

    def _build_plans(self, inspected, choices, weather, *, purpose, budget, mapped_wind, loss_channel,
                     basis, parent, authority_id, family, changes=None):
        check_documents(inspected)
        check_budget(inspected, budget)
        prior = parent_charges(parent)
        domain.require(budget >= prior, "budget does not cover verified parent attempts")
        if budget > prior:
            check_launch_authority(inspected, purpose, (name or "field" for name, _ in choices), budget)
        series = weather or inspected.weather()
        if weather is not None:
            domain.require(series == inspected.weather(), "weather differs from source packet")
        if (packet_load := inspected.optional_load()) is not None:
            domain.require(packet_load.timestamps_utc == series.timestamps_utc,
                           "load and weather intervals differ")
        wind = series.wind_m_s is not None if mapped_wind is None else mapped_wind
        domain.require(wind == (series.wind_m_s is not None), "wind mapping differs from source packet")
        station = inspected.site()
        if parent:
            original = self._inspection(parent.execution.model.spec.ledger.evidence_id)
            domain.require(parent.execution.model.spec.ledger.scope == inspected.scope
                           and original.site() == station and original.weather() == series,
                           "verified parent scope, site or weather differs")
            domain.require(not parent.holds.prohibits("compare"), "baseline comparison prohibited")
        preliminary = (parent.execution.model.spec.intent.weather_sha256 if parent else
                       domain.fingerprint("weather-series", series, station.offset))
        requests = []
        for name, snapshots in choices:
            options = dict(scope=inspected.scope, purpose=purpose, components=snapshots, mapped_wind=wind,
                           budget=budget, parent=parent, loss_channel=loss_channel, basis=basis,
                           granted_uses=inspected.granted_uses, disclosure_sha256=inspected.disclosure_sha256)
            options.update(project_context(inspected, purpose == "as_built", name, authority_id, parent=parent))
            requests.append(self._preflight(inspected, options, preliminary, authority_id, family, changes))
        if not any(model.feasible for _, _, model, _ in requests):
            reasons = tuple(f"{options.get('candidate_id', 'field')}: {finding.detail}"
                            for options, _, model, _ in requests for finding in model.findings
                            if finding.status == "hard_infeasible")
            raise ValueError("hard_infeasible: " + "; ".join(reasons))
        met, sit = self._station_inputs(station, series, parent)
        plans = []
        for options, initial_policy, initial_model, initial_owner in requests:
            policy, model, field, owner = solve(inspected.ledger, weather_digest=sha256(met).hexdigest(), **options)
            domain.require((policy, model.findings, owner) == (initial_policy, initial_model.findings, initial_owner),
                           "weather conversion changed the authorized policy or feasibility")
            if not options["comparison"]:
                policy = inspection_policy(policy, inspected)
            if model.feasible:
                execution, inputs = self._compile(model, field, placement(model, field), station, series, met, sit,
                                                  options["components"], parent)
                plan = approval(model, policy, owner, execution, parent,
                                installed_reference=options.get("installed_reference"))
                self._inputs[execution.execution_id] = inputs
            else:
                candidate = domain.CandidatePlan(options["candidate_id"], model)
                plan = domain.StudyPlan(domain.fingerprint("infeasible-model", model), policy, (candidate,), owner, parent)
            self._remember_plan(plan)
            plans.append(plan)
        return tuple(plans)

    def _station_inputs(self, station, series, parent):
        if parent:
            inputs = self.compiled_inputs(parent.execution)
            weather = {item.role: inputs[item.name] for item in parent.execution.dependencies
                       if item.role in ("MET", "SIT")}
            return weather["MET"], weather["SIT"]
        key = station, series
        if key not in self._stations:
            self._stations[key] = self.provider.convert(station, series)
        return self._stations[key]

    def _compile(self, model, field, origins, station, weather, met, sit, components, parent):
        panel = self._component_bytes(components[0])
        inverter = self._component_bytes(components[1])
        parent_variant = self._parent_variant(parent)
        compiled = self.provider.compile(model, field, origins, station, weather, met, sit, panel,
                                         inverter, parent_variant=parent_variant)
        execution = compile_native_plan(model, dependencies=compiled.dependencies,
                                        materialization_sha256=compiled.materialization_sha256,
                                        runtime=self.provider.runtime, output=compiled.output)
        inputs = dict(compiled.inputs)
        domain.require(set(inputs) == {item.name for item in execution.dependencies},
                       "compiled input inventory mismatch")
        return execution, inputs

    def _execute_candidate(self, plan, candidate):
        execution = candidate.plan
        domain.require(type(execution) is domain.NativeExecutionPlan, "candidate is not executable")
        key = (plan.plan_sha256, candidate.candidate_id)
        prior = self._receipts.get(key)
        if prior is not None:
            return domain.ReceiptBinding(candidate.candidate_id, prior)
        inputs = self._inputs.get(execution.execution_id)
        domain.require(inputs is not None, "compiled native inputs unavailable")
        request_id = self._request_id(plan, candidate.candidate_id)
        case_id = domain.fingerprint("native-case", plan.policy.scope,
                                     plan.baseline.run_id if plan.baseline else "acquisition")
        if plan.physical_request_sha256 in self._unchanged:
            case_id = domain.fingerprint("single-run", plan.physical_request_sha256)
        self._jobs[request_id] = "running"
        allowance = plan.policy.budget - parent_charges(plan.baseline)
        session = self.sessions(inputs, case_id=case_id, budget=allowance, replay=False)
        receipt = session.run(execution, request_id=request_id,
                              original_request_sha256=plan.physical_request_sha256,
                              effective_request_sha256=plan.physical_request_sha256)
        inspection = self._inspection(plan.policy.ledger.evidence_id)
        field = model_geometry(inspection, execution.model)
        self.provider.validate(receipt, inputs, self.provider.results(receipt, replay=False),
                               inspection.weather(), placement(execution.model, field))
        grid_energy(receipt)
        self._jobs[request_id] = "succeeded"
        self._receipts[key] = receipt
        return domain.ReceiptBinding(candidate.candidate_id, receipt)

    def _artifact(self, reference, *, schedule=None, load=None):
        if type(reference) is domain.StudyArtifact:
            return reference
        adjudication = self._adjudication(reference)
        tariff = schedule.terms_sha256(load) if schedule is not None else None
        if tariff is None and adjudication.settlement:
            tariff = adjudication.settlement[0].tariff_sha256
        load_sha = load.source_sha256 if load is not None else None
        if load_sha is None and "evidence/load.json" in self._repricing.get(adjudication, {}):
            load_sha = json.loads(self._repricing[adjudication]["evidence/load.json"])["source_sha256"]
        if load_sha is None and adjudication.settlement and adjudication not in self._repricing:
            packet_load = self._inspection(adjudication.plan.policy.ledger.evidence_id).optional_load()
            if packet_load is not None:
                load_sha = packet_load.source_sha256
        request = domain.SealedRequest(adjudication.plan.physical_request_sha256,
                                       adjudication.plan.policy.ledger.evidence_id, tariff, load_sha)
        return domain.StudyArtifact(request, adjudication.plan.plan_sha256, adjudication,
                                    self._asset_records(adjudication))

    def _evidence_bytes(self, adjudication):
        plan = adjudication.plan
        packet = self._inspection(plan.policy.ledger.evidence_id)
        files = packet.assets()
        if plan.baseline:
            parent = self._inspection(plan.baseline.execution.model.spec.ledger.evidence_id)
            files.update((name.replace("evidence/", "evidence/parent/", 1), content)
                         for name, content in parent.assets().items())
        executed = {binding.candidate_id for binding in adjudication.receipts}
        for candidate in plan.candidates:
            if candidate.candidate_id not in executed and isinstance(candidate.plan, domain.NativeExecutionPlan):
                prefix = f"evidence/planned/{candidate.plan.execution_id}/"
                inputs = self.compiled_inputs(candidate.plan)
                for dependency in candidate.plan.dependencies:
                    domain.require(dependency.redistributable, "restricted planned dependency: local replay only")
                    files[prefix + dependency.name] = inputs[dependency.name]
        if adjudication in self._repricing:
            files.update(self._repricing[adjudication])
        elif adjudication.settlement:
            schedule = schedule_for(plan.policy, packet)
            packet_load = packet.optional_load()
            domain.require(schedule is not None
                           and schedule.terms_sha256(packet_load) == adjudication.settlement[0].tariff_sha256,
                           "missing original commercial binding")
            files["evidence/approved-tariff.json"] = domain.canonical_bytes(schedule)
            if packet_load is not None:
                files["evidence/load.json"] = domain.canonical_bytes(packet_load)
        return files

    def _result_bytes(self, receipt):
        if receipt.run_id in self._verified_results:
            return self._verified_results[receipt.run_id]
        return self.provider.results(receipt, replay=False)

    def _asset_records(self, adjudication):
        commercial = ("evidence/reprice.json", "evidence/load.json", "evidence/approved-tariff.json")
        records = [domain.Asset(name, sha256(content).hexdigest(), "settlement" if name in commercial else "evidence")
                   for name, content in self._evidence_bytes(adjudication).items()]
        for receipt in self.get_results(adjudication):
            inputs = self._inputs.get(receipt.execution.execution_id, {})
            for dependency in receipt.execution.dependencies:
                if dependency.redistributable and dependency.name in inputs:
                    records.append(domain.Asset(f"runs/{receipt.run_id}/native/{dependency.name}",
                                                dependency.sha256, "native"))
            result = self._result_bytes(receipt)
            records.append(domain.Asset(f"runs/{receipt.run_id}/native/UserHourly/Intervals.csv",
                                        sha256(result).hexdigest(), "native"))
        return tuple(records)

    def _asset_bytes(self, artifact, supplied):
        if supplied is not None:
            return dict(supplied)
        if artifact.study_id in self._assets:
            return dict(self._assets[artifact.study_id])
        bundle = self._evidence_bytes(artifact.adjudication)
        for receipt in self.get_results(artifact):
            inputs = self._inputs.get(receipt.execution.execution_id, {})
            for dependency in receipt.execution.dependencies:
                if dependency.redistributable and dependency.name in inputs:
                    bundle[f"runs/{receipt.run_id}/native/{dependency.name}"] = inputs[dependency.name]
            bundle[f"runs/{receipt.run_id}/native/UserHourly/Intervals.csv"] = self._result_bytes(receipt)
        return bundle

    def _component_input(self, data, kind):
        if isinstance(data, Document):
            return data.data, kind or component_kind(data)
        return data, kind

    def _component_bytes(self, snapshot):
        domain.require(snapshot.sha256 in self._components, "component was not prepared by this service")
        return self._components[snapshot.sha256]

    def _parent_variant(self, parent):
        if parent is None:
            return None
        execution = parent.execution
        inputs = self._inputs.get(execution.execution_id)
        domain.require(inputs is not None, "parent native inputs unavailable")
        item = next(item for item in execution.dependencies if item.role == "variant")
        return inputs[item.name]

    def _inspection(self, value):
        if type(value) is Inspection:
            known = self._inspections.get(value.evidence_id)
            domain.require(known is None or known == value, "unregistered inspection changed")
            if known is None:
                rebuilt = reconstruct_inspection(value.scope, value.assets(), trusted_reviews=self.trusted_reviews)
                domain.require(rebuilt == value, "stale source evidence")
            self._inspections[value.evidence_id] = value
            return value
        domain.require(type(value) is str, "inspection or evidence ID required")
        result = self._inspections.get(value)
        domain.require(result is not None, "unknown evidence ID")
        return result

    def _receipt_from(self, value):
        if type(value) is domain.NativeReceipt:
            return value
        if type(value) is domain.Adjudication:
            domain.require(value.plan.baseline or value.receipts, "missing native baseline")
            return value.plan.baseline or value.receipts[0].receipt
        if type(value) is domain.StudyArtifact:
            return self._receipt_from(value.adjudication)
        raise ValueError("native receipt or study required")

    def _adjudication(self, value):
        if type(value) is domain.Adjudication:
            return value
        if type(value) is domain.StudyArtifact:
            return value.adjudication
        if type(value) is str and value in self._adjudications:
            return self._adjudications[value]
        if type(value) is domain.StudyPlan and value.plan_sha256 in self._adjudications:
            return self._adjudications[value.plan_sha256]
        raise ValueError("study results are not available")

    def _remember_plan(self, plan):
        self._plans[plan.plan_sha256] = plan

    def _approve(self, plan, approved):
        domain.require(type(plan) is domain.StudyPlan, "execute a StudyPlan")
        domain.require(type(approved) is str and approved == plan.plan_sha256, "stale approval")
        self._remember_plan(plan)

    @staticmethod
    def _request_id(plan, candidate_id):
        return domain.fingerprint("native-job", plan.plan_sha256, candidate_id)

    @staticmethod
    def _basis(value):
        if value is None or type(value) is domain.ZeroLossBasis:
            return value
        if type(value) is str:
            return domain.ZeroLossBasis(value, "explicit independent comparison basis")
        raise ValueError("zero-loss basis must be a ZeroLossBasis or authority ID")
