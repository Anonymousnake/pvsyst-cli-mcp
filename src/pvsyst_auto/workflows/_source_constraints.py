"""Assess original source constraints independently of equipment selection."""
from __future__ import annotations

from ._account_constraints import account_check
from ._beam_constraints import beam_check
from ._constraint_text import SourceText
from ._spacing_constraints import spacing_check
from ._voltage_constraints import voltage_check


def assess_constraints(documents):
    texts = [SourceText(source, block) for source, block in documents if block.text]
    checks = []
    for assess in (account_check, spacing_check, voltage_check, beam_check):
        check = assess(texts)
        if not check:
            continue
        groups = {item["group"] for item in check["evidence"] if item.get("group")}
        if len(groups) > 1:
            issue = "Constraint evidence spans distinct design groups"
            check.update(status="unverified", message=issue,
                         calculations={"groups": sorted(groups), "unverified": [issue]},
                         action="Separate the design groups and bind the controlling sources for each assessment.")
        checks.append(check)
    return checks
