"""Validate and apply a load profile in a new project variant."""
from pvsyst_auto.native.load_records import _apply_block, _require_scope, flat_load

def create_native_load_variant(store, *, project, source_variant, new_variant, load,
                               dry_run=True, variant_name=None, add_utf8_bom=False):
    """Preview or create a NEW VC supporting constant/monthly/daily/household/probability and hourly manifests."""
    if isinstance(load, dict) and load.get("mode") == "hourly":
        if set(load) != {"mode", "load_manifest_name"}:
            raise ValueError("hourly load accepts only mode and load_manifest_name")
        manifest_name = load["load_manifest_name"]
        if not isinstance(manifest_name, str) or not manifest_name.strip():
            raise ValueError("load_manifest_name must be a non-empty manifest filename")
        from pvsyst_auto.energy.profiles import create_load_variant
        return create_load_variant(store, project=project, source_variant=source_variant, new_variant=new_variant,
                                   load_manifest_name=manifest_name, dry_run=dry_run,
                                   variant_name=variant_name, add_utf8_bom=add_utf8_bom)

    def build(*, text, lines, **_):
        arrays, system = store._sections(lines)
        if bool(_require_scope(store, lines, arrays, system) & 0x00080000) != bool(flat_load(lines)):
            raise ValueError("Root bit19 and the existing load block disagree; refusing to guess")
        candidate_lines = _apply_block(list(lines), load, "\r\n" if "\r\n" in text else "\n")

        def verify(checked, _, res):
            checked_arrays, _ = store._sections(checked)
            verified = flat_load(checked)
            if verified is None or not checked_arrays:
                raise ValueError("Candidate lost its load block or subarray")
            res["load_mode"] = verified[2]

        return {"candidate_lines": candidate_lines, "verify": verify}

    from pvsyst_auto.project.transactions import run_new_variant_transaction
    return run_new_variant_transaction(store, project=project, source_variant=source_variant, new_variant=new_variant,
                                       dry_run=dry_run, add_utf8_bom=add_utf8_bom, variant_name=variant_name,
                                       build=build, source_changed_error="Template changed while preparing the load variant")
