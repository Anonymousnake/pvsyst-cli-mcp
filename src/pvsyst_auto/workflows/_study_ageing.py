"""Isolated ageing scans for feasibility studies, including reused source projects."""
from pathlib import Path
import re

from pvsyst_auto.energy.ageing import load_ageing_batch_curve
from pvsyst_auto.scene.native_records import _next_variant_id
from pvsyst_auto.results import BATCH_ENERGY_TO_KWH
from pvsyst_auto.workflows.batch import run_batch_sweep


def study_ageing_sweep(cli, store, *, project, variant, study, years, financial, dry_run):
    stage = {"stage": "ageing_sweep", "status": "planned", "years": years,
             "source_variant": variant, "writes": ["new variant", "batch inputs", "batch summary"]}
    if not project or not variant:
        if dry_run:
            return stage, None
        raise ValueError("Ageing requires a resolved baseline project and variant")
    project = Path(project).name
    stage["project"] = project
    with store.lock:
        target = _next_variant_id(store, project)
        stage["variant"] = target
        if dry_run and not store._path(project, variant).is_file():
            return stage, None  # The design is itself a preview.
        source = store.inspect_parameters(project, variant)
        stage["source_sha256"] = source["sha256"]
        ageing = source.get("ageing") or {}
        changes = {}
        if ageing.get("mode") == "absent":
            rate = round(max(0.0, min(5.0, float(financial.get("annual_degradation_pct", 0.4)))), 2)
            changes["ageing_updates"] = {"simulation_year": years[0], "annual_module_degradation_percent": rate}
        elif ageing.get("enabled") is False:
            changes["ageing_enabled"] = True
        stage["changes"] = changes
        if dry_run:
            return stage, None
        clone = store.clone(project, variant, target)
        if clone["sha256"] != source["sha256"]:
            raise ValueError("Source variant changed while preparing ageing scan")
        if changes:
            store.update_parameters(project, target, clone["sha256"], 1, 1, **changes, dry_run=False)

    slug = re.sub(r"[^A-Za-z0-9_-]+", "_", study).strip("_-") or "study"
    name = f"{slug[:48]}_ageing_{target}"
    suffix = 2
    while (store.workspace / "UserBatch" / f"{name}_BatchParams.CSV").exists():
        name = f"{slug[:42]}_ageing_{target}_{suffix}"
        suffix += 1
    result = run_batch_sweep(cli, project=project, variant=target, sweep_name=name,
                             grid={"simulation_year": years}, result_variables=["E_Grid", "PR"],
                             sort_by="E_Grid", dry_run=False, background=False)
    if result.get("status") != "completed" or not result.get("results_complete"):
        reasons = result.get("issues") or result.get("warnings") or ["incomplete results"]
        raise ValueError(f"Ageing batch sweep failed for {project}/{target}: " + "; ".join(map(str, reasons)))
    summary = Path(result["artifacts"]["batch_summary"])
    anchors = load_ageing_batch_curve(summary, BATCH_ENERGY_TO_KWH)
    if sorted(anchors) != years:
        raise ValueError(f"Ageing years returned {sorted(anchors)}, expected {years}")
    stage.update(status="completed", batch_csv=summary.name, completed_count=len(anchors), warnings=result["warnings"])
    return stage, result
