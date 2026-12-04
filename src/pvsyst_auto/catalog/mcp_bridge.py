"""Workspace-bounded MCP integration bridge for the independent component catalog."""
from __future__ import annotations

import difflib
import json
import math
import os
from pathlib import Path
from typing import Any

from pvsyst_auto.catalog.pipeline import audit_datasheet, synthesize_audited_candidate
from pvsyst_auto.catalog.specs import EXTRA_FIELD_UNITS, FIELD_SPECS, LEGACY_TO_CATALOG_KEY
from pvsyst_auto.catalog.store import CatalogPostCommitError, CatalogStore, assert_no_reparse_ancestors
from pvsyst_auto.components.builder import (
    _commit_sourced_component,
    _validate_candidate_bytes,
    battery_curve_inventory,
    build_datasheet_web_queries,
    build_sourced_component,
)
from pvsyst_auto.components.editor import curve_inventory
from pvsyst_auto.project.paths import is_reparse_point, workspace_file
from pvsyst_auto.workflows.sourced_design import (
    CASE_SENSITIVE_UNIT_FORMS,
    UNIT_FORMS,
    _normalize_unit,
    bind_source_values,
)

_LEGACY_3V_UNITS: dict[str, tuple[str, ...]] = {
    "VNomEff1": ("V",), "VNomEff2": ("V",), "VNomEff3": ("V",),
    "EfficMaxV1": ("%",), "EfficMaxV2": ("%",), "EfficMaxV3": ("%",),
    "EfficEuroV1": ("%",), "EfficEuroV2": ("%",), "EfficEuroV3": ("%",),
}


def _approved_mcp_catalog_root(workspace: Path) -> Path:
    env_root = os.environ.get("PVSYST_CATALOG_DIR", "").strip()
    if env_root:
        raw_approved = Path(env_root).expanduser()
        assert_no_reparse_ancestors(raw_approved, label="PVSYST_CATALOG_DIR")
        return raw_approved.resolve()
    assert_no_reparse_ancestors(workspace, label="Workspace")
    ws_resolved = workspace.resolve(strict=True)
    ud = ws_resolved / "UserData"
    if is_reparse_point(ud):
        raise ValueError("Workspace UserData directory cannot be a symlink or reparse point")
    approved_root = ud / "ComponentCatalog"
    if is_reparse_point(approved_root):
        raise ValueError("Workspace ComponentCatalog directory cannot be a symlink or reparse point")
    return approved_root.resolve()


def resolve_mcp_catalog_dir(workspace: Path, catalog_dir: str | None) -> Path:
    """Resolve an MCP catalog selector strictly inside the server-approved catalog root.

    Approved root is `PVSYST_CATALOG_DIR` when explicitly configured by the server host,
    otherwise `<workspace>/UserData/ComponentCatalog`. Caller-supplied paths may select
    either the approved root itself or a safe relative/contained subdirectory under it.
    """
    approved_root = _approved_mcp_catalog_root(workspace)

    if catalog_dir is None:
        return approved_root
    if not isinstance(catalog_dir, str):
        raise ValueError("catalog_dir must be a string path inside the approved catalog root")
    cleaned = catalog_dir.strip()
    if not cleaned:
        return approved_root
    if not cleaned.isprintable() or any(ch in cleaned for ch in ("\r", "\n", "\t", "\x00")):
        raise ValueError("catalog_dir contains invalid control characters")

    raw_path = Path(cleaned)
    if raw_path.is_absolute():
        assert_no_reparse_ancestors(raw_path, label="catalog_dir")
        resolved = raw_path.resolve()
        if resolved != approved_root and approved_root not in resolved.parents:
            raise ValueError(
                f"MCP catalog_dir must resolve inside the approved catalog root ({approved_root})"
            )
        return resolved

    if raw_path.drive or raw_path.anchor or ".." in raw_path.parts or "\\" in cleaned:
        raise ValueError("Relative MCP catalog_dir must not contain drive prefixes, '..' or backslashes")
    candidate = approved_root / raw_path
    assert_no_reparse_ancestors(candidate, label="catalog_dir")
    resolved = candidate.resolve()
    if resolved != approved_root and approved_root not in resolved.parents:
        raise ValueError(
            f"MCP catalog_dir must resolve inside the approved catalog root ({approved_root})"
        )
    return resolved


def list_mcp_catalog_components(
    workspace: Path,
    *,
    component_type: str,
    query: str = "",
    offset: int = 0,
    limit: int = 100,
    min_power_w: float | None = None,
    max_power_w: float | None = None,
    bifacial: bool | None = None,
    min_system_voltage_v: float | None = None,
    min_mppt: int | None = None,
    manufacturer: str | None = None,
    catalog_dir: str | None = None,
) -> dict[str, Any]:
    """List catalog components through MCP with workspace-bounded roots and full filter parity."""
    raw_type = str(component_type or "").strip().upper()
    if raw_type not in ("PAN", "OND", "BTR", "BESS"):
        raise ValueError(f"Component catalog supports PAN, OND, and BTR/BESS only (got {component_type!r})")
    if type(offset) is not int or type(limit) is not int or offset < 0 or not 1 <= limit <= 200:
        raise ValueError("Offset must be >= 0 and limit between 1 and 200")
    for fname, fval in (
        ("min_power_w", min_power_w),
        ("max_power_w", max_power_w),
        ("min_system_voltage_v", min_system_voltage_v),
    ):
        if fval is not None:
            if isinstance(fval, bool) or not isinstance(fval, (int, float)):
                raise ValueError(f"{fname} must be a non-negative finite number")
            try:
                fv = float(fval)
            except OverflowError as exc:
                raise ValueError(f"{fname} must be a non-negative finite number") from exc
            if not math.isfinite(fv) or fv < 0:
                raise ValueError(f"{fname} must be a non-negative finite number")
    if min_power_w is not None and max_power_w is not None and min_power_w > max_power_w:
        raise ValueError("min_power_w must be <= max_power_w")
    if bifacial is not None and type(bifacial) is not bool:
        raise ValueError("bifacial filter must be a strict boolean")
    if min_mppt is not None and (type(min_mppt) is not int or min_mppt < 1):
        raise ValueError("min_mppt must be a positive integer")

    approved_root = _approved_mcp_catalog_root(workspace)
    resolved_dir = resolve_mcp_catalog_dir(workspace, catalog_dir)
    rows = CatalogStore(resolved_dir, allowed_root=approved_root).search(
        component_type=raw_type,
        manufacturer=manufacturer,
        query=query,
        min_power_kw=(min_power_w / 1000.0) if min_power_w is not None else None,
        max_power_kw=(max_power_w / 1000.0) if max_power_w is not None else None,
        bifacial=bifacial,
        min_system_voltage_v=min_system_voltage_v,
        min_mppt=min_mppt,
    )
    return {
        "library": "catalog",
        "catalog_dir": str(resolved_dir),
        "total": len(rows),
        "offset": offset,
        "items": rows[offset : offset + limit],
    }


def _strict_binder_field_specs(component_type: str) -> dict[str, tuple[tuple[str, ...], tuple[str, str]]]:
    """Build `bind_source_values` field_specs covering all numeric catalog fields, extras, and aliases."""
    cat_type = "BESS" if component_type == "BTR" else component_type
    specs = FIELD_SPECS[cat_type]
    extras = EXTRA_FIELD_UNITS.get(cat_type, {})
    out: dict[str, tuple[tuple[str, ...], tuple[str, str]]] = {}

    def _norm_units(raw_units: tuple[str, ...]) -> tuple[str, ...]:
        units: list[str] = []
        for u in raw_units:
            if u in CASE_SENSITIVE_UNIT_FORMS:
                norm = CASE_SENSITIVE_UNIT_FORMS[u]
            else:
                norm = UNIT_FORMS.get(u.casefold())
            if norm and norm not in units:
                units.append(norm)
        return tuple(units)

    for key, spec in specs.items():
        if spec.value_kind not in ("float", "int"):
            continue
        unit_tuple = _norm_units(spec.allowed_units)
        if unit_tuple:
            out[key] = (unit_tuple, ("catalog", key))

    for key, (canon_u, allowed_u) in extras.items():
        if canon_u in ("list", "dict"):
            continue
        unit_tuple = _norm_units(allowed_u)
        if unit_tuple:
            out[key] = (unit_tuple, ("catalog", key))

    for alias, canon in LEGACY_TO_CATALOG_KEY.get(cat_type, {}).items():
        if canon in out:
            out[alias] = out[canon]

    if cat_type == "OND":
        for k, u_tuple in _LEGACY_3V_UNITS.items():
            out[k] = (u_tuple, ("catalog", k))
    return out


def _extract_field_sources(declarations: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    field_sources: dict[str, dict[str, Any]] = {}
    for decl in declarations:
        fk = decl.get("field")
        sid = decl.get("source_id")
        if not isinstance(fk, str) or not isinstance(sid, str):
            continue
        rec: dict[str, Any] = {"source_id": sid}
        if decl.get("page") is not None:
            rec["page"] = decl["page"]
        for k in ("excerpt", "source_value_text", "source_unit_text"):
            if isinstance(decl.get(k), str) and decl[k].strip():
                rec[k] = decl[k]
        field_sources[fk] = rec
    return field_sources


def _build_unified_strict_component(
    store,
    *,
    component_type: str,
    new_name: str,
    manufacturer: str,
    model: str,
    sources: dict[str, dict[str, Any]],
    declarations: list[dict[str, Any]],
    chemistry: str,
    dry_run: bool,
    acknowledge_inherited_model: bool,
    accepted_assumptions: list[str] | None,
    catalog_dir: str | None,
    catalog_attributes: dict[str, Any] | None,
    cell_technology: str = "auto",
    iam_preset: str = "auto",
    advanced_physics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Single-bind, single-audit, single-synthesis, dual-preflight MCP build path."""
    result: dict[str, Any] = {
        "status": "blocked",
        "stage": "preflight",
        "dry_run": dry_run,
        "issues": [],
        "warnings": [],
        "provenance": [],
        "component_created": False,
        "artifacts": {},
        "model_refitted": False,
    }

    def issue(field: str, message: str) -> None:
        result["issues"].append({"field": field, "message": str(message)})

    if component_type not in ("PAN", "OND", "BTR"):
        issue("component_type", "Use PAN, OND, or BTR")
    for name, value in (("manufacturer", manufacturer), ("model", model)):
        if not isinstance(value, str) or not value or value != value.strip() or not value.isprintable() or len(value.encode("utf-8")) > 80:
            issue(name, "Use 1..80 UTF-8 bytes of single-line printable text without surrounding spaces")
    if type(dry_run) is not bool or type(acknowledge_inherited_model) is not bool:
        issue("options", "Use strict booleans")
    if not isinstance(declarations, list) or not declarations:
        issue("declarations", "Supply at least one cited numeric field")
    if result["issues"]:
        return result

    approved_root: Path | None = None
    resolved_cat_dir: Path | None = None
    if catalog_dir is not None:
        approved_root = _approved_mcp_catalog_root(store.workspace)
        resolved_cat_dir = resolve_mcp_catalog_dir(store.workspace, catalog_dir)

    field_specs = _strict_binder_field_specs(component_type)
    binding = bind_source_values(
        manufacturer_model=f"{manufacturer} {model}",
        sources=sources,
        declarations=declarations,
        field_specs=field_specs,
    )
    result.update(issues=binding["issues"], warnings=binding["warnings"], provenance=binding["provenance"])
    if result["issues"]:
        result["allowed_fields"] = {k: list(v[0]) for k, v in sorted(field_specs.items())}
        return result

    # Build catalog audit request ONCE from the verified bound declarations (using normalized binder units).
    norm_units_by_field = {rec["field"]: rec["unit"] for rec in binding["provenance"] if "field" in rec and "unit" in rec}
    raw_fields: dict[str, Any] = {}
    raw_units: dict[str, str] = {}
    for decl in declarations:
        fk = decl["field"]
        raw_fields[fk] = decl["value"]
        raw_units[fk] = norm_units_by_field.get(fk, decl["unit"])
    if component_type == "BTR":
        raw_fields.setdefault("chemistry", chemistry)
    if catalog_attributes:
        for ak, av in catalog_attributes.items():
            if ak in raw_fields:
                issue(f"catalog_attributes.{ak}", f"Attribute {ak!r} duplicates a declared numeric field")
                return result
            raw_fields[ak] = av

    cat_type = "BESS" if component_type == "BTR" else component_type
    with store.lock:
        target = store._path(component_type, new_name)
        manifest = workspace_file(store.workspace, "Results", new_name + ".sources.json", ".json")
        cat_req = {
            "component_type": cat_type,
            "manufacturer": manufacturer,
            "model": model,
            "native_filename": target.name,
            "sources": sources,
            "field_sources": _extract_field_sources(declarations),
            "fields": raw_fields,
            "units": raw_units,
            "accepted_assumptions": accepted_assumptions,
        }
        audit_res = audit_datasheet(cat_req)
        if audit_res["status"] != "ready":
            missing_keys = [
                *(m.get("field", "") for m in (audit_res.get("missing_required") or ()) if isinstance(m, dict)),
                *(m.get("field", "") for m in (audit_res.get("missing_recommended") or ()) if isinstance(m, dict)),
                *(m.get("field", "") for m in (audit_res.get("pending_assumptions") or ()) if isinstance(m, dict)),
            ]
            web_queries = build_datasheet_web_queries(component_type, manufacturer, model, missing_keys)
            return {
                **audit_res,
                **({"recommended_web_queries": web_queries} if web_queries else {}),
                "stage": "audit",
                "dry_run": dry_run,
                "component_created": False,
                "provenance": result["provenance"],
                "artifacts": {},
            }

        cand = synthesize_audited_candidate(
            audit_res, cell_technology=cell_technology, iam_preset=iam_preset,
            advanced_physics=advanced_physics,
        )
        if not cand["ok"]:
            return {
                **audit_res,
                "status": "blocked",
                "stage": "synthesis",
                "dry_run": dry_run,
                "component_created": False,
                "errors": [*audit_res["errors"], cand["error"]],
                "provenance": result["provenance"],
                "artifacts": {},
            }

        # Preflight workspace collisions BEFORE committing anything.
        for path in (target, manifest):
            if path.exists() or (
                path.parent.exists()
                and any(m.name.casefold() == path.name.casefold() for m in path.parent.iterdir())
            ):
                raise FileExistsError("Choose new component and source-record names; already exists: " + path.name)

        # Preflight catalog collisions BEFORE committing workspace.
        cat_store = CatalogStore(resolved_cat_dir, allowed_root=approved_root) if resolved_cat_dir is not None else None
        if cat_store is not None:
            cat_store.preflight_save(
                component_id=cand["component_id"],
                component_type=cat_type,
                native_filename=cand["native_filename"],
                has_bess_spec=cand["bess_spec"] is not None,
                overwrite=False,
            )

        data, validation, _ = _validate_candidate_bytes(
            store, component_type, cand["native_text"], bom=cand["utf8_bom"],
        )
        diff = "".join(
            difflib.unified_diff([], cand["native_text"].splitlines(keepends=True), fromfile="<zero-template>", tofile=target.name)
        )
        curves = battery_curve_inventory(cand["native_text"]) if component_type == "BTR" else curve_inventory(component_type, cand["native_text"])
        result.update(
            status="needs_review",
            stage="preview",
            model_refitted=(component_type == "PAN"),
            synthesized=True,
            synthesized_metadata=cand["synthesis_metadata"],
            artifacts={"component": str(target), "source_record": str(manifest)},
            template=None,
            requested_fields={k: str(v) for k, v in audit_res["effective_values"].items()},
            identity={"manufacturer": manufacturer, "model": model},
            unit_conversions=audit_res["unit_conversions"],
            utf8_bom=cand["utf8_bom"],
            acknowledgement=acknowledge_inherited_model,
            inherited_fields={},
            inherited_curves=curves,
            validation={k: validation[k] for k in ("structural_errors", "warnings", "known_value_errors")},
            physics_audit=audit_res,
            diff=diff[:32000],
            diff_truncated=len(diff) > 32000,
        )
        if cat_store is not None:
            result["catalog_result"] = {
                "status": "preview",
                "dry_run": dry_run,
                "created": False,
                "catalog_dir": str(resolved_cat_dir),
                "component_id": cand["component_id"],
                "native_filename": cand["native_filename"],
                "index_entry": cand["index_entry"],
                "bess_spec": cand["bess_spec"],
                "artifacts": {},
            }

        committed = _commit_sourced_component(
            store,
            component_type,
            new_name,
            data,
            manifest,
            result,
            acknowledge_inherited_model=acknowledge_inherited_model,
            ack_message="Preview the synthesized model and set acknowledge_inherited_model=true before creation",
            dry_run=dry_run,
            issue=issue,
        )
        if dry_run or not committed.get("component_created") or cat_store is None:
            return committed

        # Persist the exact same bytes and filename to the catalog; roll back workspace ONLY on pre-commit failure.
        try:
            cat_artifacts = cat_store.save_component(
                component_id=cand["component_id"],
                component_type=cat_type,
                native_filename=cand["native_filename"],
                native_bytes=data,
                index_entry=cand["index_entry"],
                provenance_record=cand["provenance_record"],
                bess_spec=cand["bess_spec"],
                overwrite=False,
            )
        except CatalogPostCommitError as exc:
            # Both workspace and catalog committed; keep both intact and surface the cleanup error explicitly.
            committed["catalog_result"].update(
                status="created",
                dry_run=False,
                created=True,
                artifacts=exc.artifacts,
                cleanup_warning=str(exc),
            )
            committed["warnings"] = [*committed.get("warnings", []), {"field": "catalog", "message": str(exc)}]
            return committed
        except BaseException as exc:
            rb_errs: list[str] = []
            for wp in (target, manifest):
                try:
                    wp.unlink(missing_ok=True)
                except OSError as rb_exc:
                    rb_errs.append(f"{wp.name}: {rb_exc}")
            if rb_errs:
                raise RuntimeError(
                    f"Catalog save failed ({exc}) after workspace commit; workspace rollback also failed: {'; '.join(rb_errs)}"
                ) from exc
            raise

        committed["catalog_result"].update(
            status="created",
            dry_run=False,
            created=True,
            artifacts=cat_artifacts,
        )
        return committed


def build_mcp_sourced_component(
    store,
    *,
    component_type: str,
    new_name: str,
    manufacturer: str,
    model: str,
    sources: dict[str, dict[str, Any]],
    declarations: list[dict[str, Any]],
    template_name: str | None = None,
    chemistry: str = "LFP",
    source_library: str = "workspace",
    dry_run: bool = True,
    acknowledge_inherited_model: bool = False,
    strict_audit: bool = False,
    accepted_assumptions: list[str] | None = None,
    catalog_dir: str | None = None,
    catalog_attributes: dict[str, Any] | None = None,
    cell_technology: str = "auto",
    iam_preset: str = "auto",
    advanced_physics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """MCP entrypoint coordinating legacy template/zero-template builds with strict catalog mode."""
    has_catalog_opts = bool(
        strict_audit
        or accepted_assumptions is not None
        or catalog_dir is not None
        or catalog_attributes is not None
    )
    if template_name is not None:
        if has_catalog_opts or advanced_physics:
            return {
                "status": "blocked",
                "stage": "preflight",
                "dry_run": dry_run,
                "component_created": False,
                "issues": [{
                    "field": "template_name",
                    "message": (
                        "strict_audit, accepted_assumptions, catalog_dir, catalog_attributes, and advanced_physics "
                        "are only supported in zero-template mode (omit template_name)"
                    ),
                }],
                "warnings": [],
                "provenance": [],
                "artifacts": {},
            }
        return build_sourced_component(
            store,
            component_type=component_type,
            template_name=template_name,
            new_name=new_name,
            manufacturer=manufacturer,
            model=model,
            sources=sources,
            declarations=declarations,
            chemistry=chemistry,
            source_library=source_library,
            dry_run=dry_run,
            acknowledge_inherited_model=acknowledge_inherited_model,
        )

    if has_catalog_opts:
        return _build_unified_strict_component(
            store,
            component_type=component_type,
            new_name=new_name,
            manufacturer=manufacturer,
            model=model,
            sources=sources,
            declarations=declarations,
            chemistry=chemistry,
            dry_run=dry_run,
            acknowledge_inherited_model=acknowledge_inherited_model,
            accepted_assumptions=accepted_assumptions,
            catalog_dir=catalog_dir,
            catalog_attributes=catalog_attributes,
            cell_technology=cell_technology,
            iam_preset=iam_preset,
            advanced_physics=advanced_physics,
        )

    # Pure legacy zero-template path (no strict_audit / no catalog_dir): keep behavior + attach advisory physics check.
    res = build_sourced_component(
        store,
        component_type=component_type,
        template_name=None,
        new_name=new_name,
        manufacturer=manufacturer,
        model=model,
        sources=sources,
        declarations=declarations,
        chemistry=chemistry,
        source_library=source_library,
        dry_run=dry_run,
        acknowledge_inherited_model=acknowledge_inherited_model,
        strict_lexer=strict_audit,
        cell_technology=cell_technology,
        iam_preset=iam_preset,
        advanced_physics=advanced_physics,
    )
    from pvsyst_auto.catalog.specs import normalize_datasheet_fields
    from pvsyst_auto.catalog.validator import validate_datasheet_physics

    raw_fields = {d["field"]: d["value"] for d in declarations if "field" in d and "value" in d}
    raw_units = {d["field"]: d["unit"] for d in declarations if "field" in d and d.get("unit")}
    if component_type == "BTR":
        raw_fields.setdefault("chemistry", chemistry)
    norm_vals, _, _ = normalize_datasheet_fields(component_type, raw_fields, raw_units)
    res["physics_audit"] = validate_datasheet_physics(component_type, norm_vals)
    return res
