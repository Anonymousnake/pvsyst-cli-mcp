# Qualify a module and inverter

Use `spec.device_check` on `pvsyst_simulate_design`. Omitting it preserves the existing design workflow. A qualified pair describes the tested files and operating range. Manufacturer authenticity, site suitability, rear-side response and annual yield need separate evidence.

```json
{
  "spec": {
    "module": {"file_name": "Module.PAN"},
    "inverter": {"file_name": "Inverter.OND"},
    "device_check": {"mode": "probe", "stc_tolerance_pct": 1.0}
  },
  "dry_run": true
}
```

1. `inspect` reads the exact loose files. Use a filename or complete manufacturer and model. Optional `candidates` cite workspace files by `filename`, `sha256`, `reference`, `origin` and optional `revision`, `width_m`, `height_m`, `power_w`, `efficiency_pct`. Ranking uses declared manufacturer, installed loose library, public manufacturer, datasheet reconstruction, unverified file, series proxy and generic in that order. Equal-ranked conflicting revisions need an explicit filename. A source label cannot authenticate a file. Proxies require `allow_proxy` and are excluded from `as_built` qualification.
2. `probe` plans an isolated experiment. Set `dry_run` to `false` to execute. Copy the plan's `key` into `expected_key` to lock the selection. The process caches up to 32 successful CSVs keyed by workspace, device identity, source, runtime, test circuit, algorithm and tolerance. It rechecks the data on each hit. Set `cache` to `false` for a fresh run.
3. `require` takes a full grid design. The execute call must qualify its selected pair before project simulation. A dry run only plans the probe. Check `device_check.native_verified` separately from the project's `native_consumption_verified`. The qualification key participates in the design evidence. A file or threshold change invalidates the key.

The single-converter circuit uses equal strings per MPPT, an 8% Voc margin and a nominal DC/AC target near 1.15. Adjust `series_modules` or `strings_per_mppt` within the voltage and current constraints. The diagnostic fixture is independent of site wiring. The horizontal front-side trial uses deterministic synthetic weather and 480 consecutive hours, with 20 midday points at five irradiance levels and four ambient temperatures. The analysis uses actual effective irradiance and cell temperature. It compares the native nominal and reference channels with the nameplate, verifies DC power against voltage times current and reports inverter efficiency by load and individual loss channels. `limits_unobserved` indicates unexcited conditions. Never infer a full I–V sweep from operating points.

The separate crystalline-silicon single-diode reference requires serialized parameters. Thin-film equipment retains its declared technology. Mismatches over the chosen tolerance (at most 1%) block qualification. The optional `refit_pan_name` and `refit_basis` on a `probe` permit a new crystalline-silicon copy using the source PAN's STC, cell count and temperature data. Only the six fit terms may change. The original stays untouched. The new file and a `Results/*.sources.json` record are created only after the candidate passes. No station production data is used. A refit remains an unverified reconstruction and requires an explicit selection for subsequent designs.
