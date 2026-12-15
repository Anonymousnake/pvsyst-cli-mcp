# Budgeted design iteration and local handover

Use `pvsyst_simulate_design` with an existing SIT/MET pair, a new grid project and `iteration`. Declare all permitted values. The baseline is always included and submitted first. No station energy, meter trace or target PR enters the search. The example assumes the named devices and weather are already present. Replace the fixture values with documented site limits.

```json
{
  "spec": {
    "new_project": "Study.PRJ",
    "purpose": "new_design",
    "year": 2020,
    "tilt": 30,
    "azimuth": 0,
    "target_dc_kw": 13.2,
    "module": {"file_name":"Module275.PAN"},
    "inverter": {"file_name":"Inverter15.OND"},
    "subarrays": [{"n_mod_serie":12, "n_string_ch":4, "n_inv_mppt":2, "n_inverter":1}],
    "weather": {"mode":"existing", "sit_name":"Site.SIT", "met_name":"Site_2020.MET"},
    "iteration": {
      "budget":3,
      "axes":{"tilt":[10,40,55]},
      "basis":"Rack positions within the permitted area",
      "objective":"grid_kwh",
      "allow_repairs":true
    },
    "delivery_zip":"Study.zip"
  },
  "dry_run": true,
  "verbose": true
}
```

## Planning and execution

1. A preview checks the baseline and orders candidates with the existing Rust BVH engine. It uses deterministic 8,760-hour clear-sky weather and simplified geometry at the baseline capacity. The estimates only determine submission order. Wiring and location-specific differences may have little or no effect on this approximation. The native evaluation uses the bound weather, device bytes, actual calendar and each candidate's own geometry. Check the returned `iteration.plan_sha256`, the full candidate list and available land.
2. Carry `plan_sha256` into `iteration.expected_plan_sha256` and execute with `dry_run=false`. Changes to the input or runtime invalidate the lock. Each alternative uses its own `_iNNN.PRJ` name. Do not reuse an existing project. The upper limit is 256 combinations and 12 `run-simulation` launches. Actual launches include native retries and any required isolated qualification. Native version, help, license and weather preparation calls do not use this simulation budget. A dry run can query PVsyst capabilities and writes no project.
3. Each submitted proposal receives an independent preflight and design digest. Only a complete, verified hourly year with matching weather, timestamps and equipment is eligible. The choices are `grid_kwh`, `specific_yield` in kWh/kWp and `min_clipping`. Ties favor higher grid energy, then fewer changes and stable candidate order. The result identifies the best eligible native run within the budget. Check `iteration.status` for partial evaluations and each candidate for blocked conditions or missing channels.
4. Optional `max_shading_pct` limits the incident irradiance reduction through horizon and near shading, computed as `100 × (1 − sum(GlobShd) / sum(GlobInc))`. Optional `max_clipping_pct` uses `100 × sum(IL_Pmax) / sum(EArray + IL_Pmax)`. If the required channel is absent the design cannot satisfy the limit. An exceeded limit can prioritize a permitted alternative. The report records its parent and reason. Repairs never bypass electrical preflight and never relax the requested limits. `allow_repairs=false` retains the original order. When no run meets all constraints, no design is recommended.
5. `iteration.gaps` orders blockers, observed single-variable impacts and missing sources. Only verified single-variable pairs get measured simulation differences. A changed placement or string arrangement is a design comparison with multiple dependent quantities. It cannot establish a single-parameter impact. No annual accuracy or uncertainty bound follows from these trials.

## Supported variation

Use `tilt` or `azimuth` on a fixed plane, `pitch_m` on a regular shed or tracker, and `backtracking` on a tracker. A `modules_per_string` trial needs one unlocked uniform subarray and must conserve the module and inverter counts and integral MPPT loading. For a ground placement, provide just `placement_id` with a subset of declared candidate IDs including the baseline. The physical placement solver still checks the site and inventory. As-built projects, documented locks, imported layouts, independent variants, automatic terrain downloads, unbounded changes, random outages, cabling feedback and nested studies cannot be varied. Use separate calls for CAD and HTML outputs.

## Handover

Optional `spec.delivery_zip` works with a single `pvsyst_simulate_design`, a completed iteration or `pvsyst_run_house_task`. The name must be new and must end in `.zip`. Output stays under `Results`. A dry run checks the target. Execution packages the selected native project, variant, available device and weather files, result evidence, assumptions, physical schedules and a comparison when present. Nonwinning projects remain in the workspace. `manifest.json` lists required items and per-file digests. `SHA256SUMS` also covers the manifest. The response supplies the archive hash. Check `delivery.status`, `package_complete`, the required-item list and unresolved external references. A ZIP can be partial, and a complete package can still require engineering review or a matching installed PVsyst database. Source text and host paths are filtered from generated summaries. Inspect original project assets for embedded metadata before sharing externally.


## Reading the evidence

`iteration.metric_sources` identifies the input basis of each score. `native_derived` means arithmetic on native output, including integrating hourly energy or dividing by installed capacity. See `iteration.units` for the clipping and shading formulas. `estimated_proxy` describes screening only. Candidates still require native execution for selection.

`evidence_status` separates execution, native input verification, review, field accuracy and ZIP coverage. `native_inputs=verified` does not establish agreement with measurements or constitute engineering approval. A complete ZIP can contain a project requiring review. Missing measurement validation is always reported as `not_assessed` here.
