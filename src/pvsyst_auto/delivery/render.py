"""Markdown and long-form CSV from the same ordered section rows."""

import csv
from html import escape
from io import StringIO

from ..domain import NeedsVerification, Recommended, StudyArtifact, Tie, Withheld
from .views import ReportViews, build_views


def _summary(views: ReportViews):
    decision = views.decision
    outcome = decision.outcome
    fields = {
        "outcome": type(outcome).__name__, "scope": decision.scope, "purpose": decision.purpose,
        **decision.metrics(),
        **decision.disclosure(), "required_evidence": decision.required_evidence,
        "study_id": decision.study_id,
    }
    if isinstance(outcome, Recommended):
        fields.update(selected_id=outcome.selected_id, margin=outcome.margin)
    elif isinstance(outcome, Tie):
        fields.update(tied_candidates=outcome.candidate_ids)
    elif isinstance(outcome, NeedsVerification):
        fields.update(missing=outcome.missing)
    elif isinstance(outcome, Withheld):
        fields.update(withheld_for=outcome.required_evidence)
    return fields


def _restrictions(views: ReportViews):
    groups = [("decision", None, views.decision.holds)]
    groups.extend(("candidate", item.candidate_id, item.holds) for item in views.candidates)
    groups.extend(("run", run.run_id, run.receipt.holds) for run in views.runs)
    for origin, identifier, restrictions in groups:
        for hold in restrictions.holds:
            yield dict(origin=origin, identifier=identifier, code=hold.code, subject=hold.subject,
                       scope=hold.scope, prohibited_uses=hold.prohibited_uses,
                       evidence_ids=hold.evidence_ids, remedy=hold.remedy)


def _sections(views: ReportViews):
    yield "Holds", list(_restrictions(views))
    yield "Evidence", [dict(plan_sha256=views.decision.plan_sha256, evidence_id=views.evidence.evidence_id,
                            ledger_id=views.evidence.ledger_id, gaps=views.evidence.gaps)]
    yield "Candidates", [
        dict(candidate_id=item.candidate_id, feasible=item.feasible, model_id=item.model_id, run_id=item.run_id)
        for item in views.candidates
    ]
    yield "Findings", [
        dict(candidate_id=item.candidate_id, status=finding.status, subject=finding.subject,
             evidence_ids=finding.evidence_ids, detail=finding.detail)
        for item in views.candidates for finding in item.findings
    ]
    yield "Runs", [
        dict(role="baseline" if run.candidate_id is None else "candidate", candidate_id=run.candidate_id,
             run_id=run.run_id, result_sha256=run.receipt.result_sha256,
             interval_count=run.receipt.execution.output.interval_count, grid_kwh=run.grid_kwh,
             grid_delta_kwh=run.grid_delta_kwh)
        for run in views.runs
    ]
    yield "Attempts", [
        dict(run_id=run.run_id, launch_id=attempt.launch_id, status=attempt.status, charged=attempt.charged)
        for run in views.runs for attempt in run.receipt.attempts
    ]
    yield "Observed losses", [
        dict(run_id=run.run_id, channel=loss.channel, loss_kwh=loss.loss_kwh,
             denominator_kwh=loss.denominator_kwh)
        for run in views.runs for loss in run.receipt.readback.loss_totals
    ]
    yield "Settlement", [
        dict(candidate_id=run.candidate_id, run_id=run.run_id, amount_minor=run.settlement.amount_minor,
             amount_delta_minor=run.amount_delta_minor, incremental_npv_minor=run.settlement.incremental_npv_minor,
             incremental_npv_delta_minor=run.incremental_npv_delta_minor, currency=run.settlement.currency,
             tariff_sha256=run.settlement.tariff_sha256, settlement_version=run.settlement.settlement_version)
        for run in views.runs if run.settlement is not None
    ]
    yield "Sources", [
        dict(source_id=source.source_id, revision=source.revision, sha256=source.sha256)
        for source in views.evidence.sources
    ]
    yield "Conflicts", [
        dict(conflict_id=item.conflict_id, code=item.code, candidate_ids=item.candidate_ids,
             affected_actions=item.affected_actions, remedy=item.remedy)
        for item in views.evidence.conflicts
    ]


def _text(value):
    if isinstance(value, tuple):
        return ", ".join(value)
    return "" if value is None else str(value)


def _markdown(value):
    text = escape(" ".join(_text(value).splitlines()), quote=False)
    for symbol in ("\\", "|", "`", "*", "[", "]", "~"):
        text = text.replace(symbol, "\\" + symbol)
    return text or "—"


def render_views(views: ReportViews) -> str:
    lines = ["# Study decision", ""]
    for key, value in _summary(views).items():
        lines.append(f"- {key}: {_markdown(value)}")
    for title, rows in _sections(views):
        if not rows:
            continue
        lines.extend(("", f"## {title}", "", "| " + " | ".join(rows[0]) + " |", "|---" * len(rows[0]) + "|"))
        for row in rows:
            lines.append("| " + " | ".join(map(_markdown, row.values())) + " |")
    return "\n".join(lines) + "\n"


def render_report(artifact: StudyArtifact) -> str:
    views = build_views(artifact)
    return render_views(views)


def render_csv(views: ReportViews) -> bytes:
    output = StringIO(newline="")
    writer = csv.writer(output)
    writer.writerow(("section", "record", "field", "value"))
    for title, rows in (("Decision", [_summary(views)]), *_sections(views)):
        for index, row in enumerate(rows, start=1):
            for key, value in row.items():
                text = _text(value)
                if isinstance(value, (str, tuple)) and text.lstrip().startswith(("=", "+", "-", "@")):
                    text = "'" + text
                writer.writerow((title, index, key, text))
    return output.getvalue().encode("utf-8")
