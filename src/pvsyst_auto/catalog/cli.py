"""Standalone CLI for the independent PVsyst component catalog (`pvsyst-catalog`)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from pvsyst_auto.catalog.pipeline import (
    audit_datasheet,
    build_catalog_batch,
    build_catalog_component,
)
from pvsyst_auto.catalog.store import CatalogStore


def _load_spec_json(path: Path) -> dict[str, Any] | list[Any]:
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    if isinstance(data, (dict, list)):
        return data
    raise ValueError("Datasheet JSON must be an object, a list of objects, or {'items': [...]}")


def _resolve_optional_cli() -> Any | None:
    cli_path = os.environ.get("PVSYST_CLI", "").strip()
    ws_path = os.environ.get("PVSYST_WORKSPACE", "").strip()
    if not cli_path or not ws_path:
        return None
    from pvsyst_auto.native.cli import PVsystCLI
    return PVsystCLI(Path(cli_path), Path(ws_path))


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False))


def _status_exit_code(status: str) -> int:
    if status in ("ready", "preview", "created", "synced"):
        return 0
    if status == "needs_confirmation":
        return 2
    return 1


def _run_command(args: argparse.Namespace) -> int:
    if args.command == "extract":
        from pvsyst_auto.catalog.datasheet_extract import extract_datasheet_draft
        draft = extract_datasheet_draft(
            component_type=args.component_type,
            datasheet_path=args.datasheet_file,
            manufacturer=args.manufacturer,
            model=args.model,
        )
        if args.output_json is not None:
            args.output_json.parent.mkdir(parents=True, exist_ok=True)
            args.output_json.write_text(json.dumps(draft, indent=2, ensure_ascii=False), encoding="utf-8")
        _print_json(draft)
        return 0 if draft["status"] == "ready" else (2 if draft["status"] in ("incomplete", "needs_review", "needs_ocr_or_vision") else 1)

    if args.command == "audit":
        loaded = _load_spec_json(args.spec_json)
        if isinstance(loaded, list):
            items = [audit_datasheet(item) for item in loaded]
            _print_json({"total": len(items), "items": items})
            codes = [_status_exit_code(it["status"]) for it in items]
            return 1 if 1 in codes else (2 if 2 in codes else 0)
        res = audit_datasheet(loaded)
        _print_json(res)
        return _status_exit_code(res["status"])

    if args.command == "build":
        loaded = _load_spec_json(args.spec_json)
        cli_obj = _resolve_optional_cli() if args.verify_native else None
        if isinstance(loaded, list):
            res = build_catalog_batch(
                loaded,
                catalog_dir=args.catalog_dir,
                dry_run=not args.apply,
                overwrite=args.overwrite,
                verify_native=args.verify_native,
                cli=cli_obj,
            )
            _print_json(res)
            codes = [_status_exit_code(it["status"]) for it in res["items"]]
            if args.apply and res.get("committed_count", 0) != res.get("total", 0):
                return 1 if 1 in codes else (2 if 2 in codes else 1)
            return 1 if 1 in codes else (2 if 2 in codes else 0)
        res = build_catalog_component(
            loaded,
            catalog_dir=args.catalog_dir,
            dry_run=not args.apply,
            overwrite=args.overwrite,
            verify_native=args.verify_native,
            cli=cli_obj,
        )
        _print_json(res)
        return _status_exit_code(res["status"])

    store = CatalogStore(args.catalog_dir)
    if args.command == "list":
        rows = store.search(
            component_type=args.component_type,
            manufacturer=args.manufacturer,
            query=args.query,
            min_power_kw=args.min_kw,
            max_power_kw=args.max_kw,
            ac_voltage_v=args.ac_voltage,
            coupling_type=args.coupling,
            verified_only=args.verified_only,
        )
        _print_json({"count": len(rows), "components": rows})
        return 0

    if args.command == "inspect":
        _print_json(store.get(args.component_id))
        return 0

    if args.command == "sync":
        res = store.sync_to_workspace(
            args.workspace,
            component_ids=args.component_ids,
            overwrite=args.overwrite,
            include_bess_specs=args.include_bess_specs,
        )
        _print_json(res)
        return 0

    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pvsyst-catalog",
        description="Standalone datasheet-to-PVsyst component library builder (PAN, OND, BTR + BESS Spec).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_extract = sub.add_parser("extract", help="Extract a physics-checked component draft from a PDF or text datasheet")
    p_extract.add_argument("datasheet_file", type=Path, help="Path to manufacturer datasheet (.pdf, .txt, or .md)")
    p_extract.add_argument("--type", dest="component_type", choices=("PAN", "OND", "BTR"), required=True)
    p_extract.add_argument("--manufacturer", default=None)
    p_extract.add_argument("--model", default=None)
    p_extract.add_argument("--output-json", type=Path, default=None, help="Optional path to save extracted draft JSON")

    p_audit = sub.add_parser("audit", help="Audit extracted datasheet JSON for missing fields and physics errors")
    p_audit.add_argument("spec_json", type=Path, help="Path to extracted datasheet JSON file")

    p_build = sub.add_parser("build", help="Preview (default) or build component(s) into the independent catalog")
    p_build.add_argument("spec_json", type=Path, help="Path to extracted datasheet JSON file")
    p_build.add_argument("--catalog-dir", type=Path, default=None, help="Catalog directory (or PVSYST_CATALOG_DIR)")
    p_build.add_argument("--apply", action="store_true", help="Write component files to disk (default: dry-run preview)")
    p_build.add_argument("--overwrite", action="store_true", help="Allow replacing an existing catalog entry")
    p_build.add_argument("--verify-native", action="store_true", help="Probe PVsystCLI availability and validate in isolated store")

    p_list = sub.add_parser("list", help="Search and list components in the independent catalog")
    p_list.add_argument("--catalog-dir", type=Path, default=None)
    p_list.add_argument("--type", dest="component_type", choices=("PAN", "OND", "BESS", "BTR"), default=None)
    p_list.add_argument("--manufacturer", default=None)
    p_list.add_argument("--query", default=None)
    p_list.add_argument("--min-kw", type=float, default=None)
    p_list.add_argument("--max-kw", type=float, default=None)
    p_list.add_argument("--ac-voltage", type=float, default=None)
    p_list.add_argument("--coupling", default=None)
    p_list.add_argument("--verified-only", action="store_true")

    p_inspect = sub.add_parser("inspect", help="Inspect one component's index entry, provenance, and BESS spec")
    p_inspect.add_argument("component_id", help="Component ID in catalog_index.json")
    p_inspect.add_argument("--catalog-dir", type=Path, default=None)

    p_sync = sub.add_parser("sync", help="Export catalog .PAN/.OND/.BTR files into a PVsyst workspace ComposPV/")
    p_sync.add_argument("--workspace", type=Path, required=True, help="Target PVsyst8.1_Data workspace directory")
    p_sync.add_argument("--catalog-dir", type=Path, default=None)
    p_sync.add_argument("--id", dest="component_ids", action="append", default=None, help="Component ID(s) to sync")
    p_sync.add_argument("--overwrite", action="store_true", help="Overwrite existing workspace files")
    p_sync.add_argument("--include-bess-specs", action="store_true", help="Also sync .bess.json to UserData/BessCatalog")

    args = parser.parse_args(argv)
    try:
        return _run_command(args)
    except (json.JSONDecodeError, ValueError, TypeError, FileExistsError, FileNotFoundError, OSError, RuntimeError, TimeoutError) as exc:
        _print_json({
            "status": "error",
            "command": args.command,
            "error_type": type(exc).__name__,
            "message": str(exc),
        })
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
