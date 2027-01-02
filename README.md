# PVsyst CLI MCP

**English** · [简体中文](README.zh-CN.md) · [Migration from v0.109.0](docs/v2/migration-guide.md) · [MIT license](LICENSE)

**V2 · 0.251.2 engineering contract**

Design fixed-tilt, single-axis tracking, east-west dome ground arrays, conventional commercial and industrial roofs and PV+BESS storage systems on Windows x64, with local EPW/TMY3 or online weather (PVGIS, NASA POWER, Open-Meteo), PVGIS/DEM far horizons, external 3D obstacles, roof parapets, bifacial modules, heterogeneous multi-model subarrays with shared-inverter PowerSharing, full PAN/OND/BTR component modeling, granular physical losses, 3D equipment siting/two-pole DC & AC cable routing with USD lifecycle ranking, weak-grid `E_Miss` readback and single-pass official PVsyst PDF reports. The CLI and MCP server share 11 tools for finding local equipment, simulating options, evaluating pricing/BESS/BOM and exporting a study. The [contract](docs/v2/v2-contracts.md) defines the requests and the [capability ledger](docs/v2/capability-ledger.json) identifies their checks.

## Start in a project workspace

Use a tested Windows wheel and a licensed PVsyst 8 installation for native simulation. Keep one native process per Windows profile. CI exercises CPython 3.10 and 3.12. From PowerShell, install the wheel with the optional PDF reader as needed.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install ".\pvsyst_cli_mcp-0.251.2-cp310-abi3-win_amd64.whl[pdf]"
```

Set `PVSYST_WORKSPACE` to a dedicated project directory or start in that directory. Launch `pvsyst-mcp` or `pvsyst-cli-mcp` from the same environment for MCP over stdio. Set `PVSYST_CLI` if the executable is outside the default installation. Internal study data belongs in `.pvsyst/studies/<study_id>/`. Use relative paths and new destination names for exports.

Find real model names and weather files first. Replace the example files and equipment below with local matches. The final command checks a 60 kWp roof design without starting a simulation.

```powershell
pvsyst status
pvsyst catalog --kind modules --query 580
pvsyst catalog --kind sites
pvsyst inspect --paths roof.dxf --paths wiring.csv
'{"design":{"family":"ci_roof","site":"Mesa.SIT","weather":"weather.csv","module":"M580","inverter":"I50","target_kwp":60,"geometry":{"width_m":40,"depth_m":30,"tilt_deg":10}},"preview_only":true}' | pvsyst design --json -
```

For a simulation, omit `preview_only` or set it to `false`. Ask only for missing physical inputs that matter to the calculation. You can run directly with explicit engineering assumptions. No client-supplied hashes or separate execution step are required.

## Compare roof tilts in one request

Pass this object to `pv_compare` or save it as `tilts.json` and run `Get-Content -Raw tilts.json | pvsyst compare --json -`. The default objective is energy. To compare first-year revenue, set `objective` to `year1_revenue` and provide `pricing`, for example `{"export_rate":0.42,"currency":"CNY"}`.

```json
{
  "base": {
    "family": "ci_roof", "site": "Mesa.SIT", "weather": "weather.csv",
    "module": "M580", "inverter": "I50", "target_kwp": 60
  },
  "candidates": [
    {"name": "south-10", "design": {"geometry": {"width_m": 40, "depth_m": 30, "tilt_deg": 10}}},
    {"name": "south-15", "design": {"geometry": {"width_m": 40, "depth_m": 30, "tilt_deg": 15}}}
  ]
}
```

Read `provenance` before reporting a result. Explain `facts` from source files, `assumptions` supplied for the study and `defaults` applied by the system separately. List `unverified_items` as open risks, including roof structure or unknown export constraints. An omitted export limit leaves the model without an additional cap. Setting `export_limit_kw` to zero models zero export.

Use the returned `study_id` or `run_id` for results, pricing and export. For example, `pvsyst results --run-id south-10 --view hourly --limit 24` requests one day of hourly data if that run ID exists. Repricing uses saved intervals without another simulation.

## Shared tools and commands

| MCP | CLI | Purpose |
|---|---|---|
| `pv_status` | `status` | Check the local runtime and capabilities. No arguments. |
| `pv_catalog` | `catalog` | Find components, sites, weather files, projects and variants. |
| `pv_inspect` | `inspect` | Read a nonempty list of workspace paths. |
| `pv_component` | `component` | Inspect a PAN, OND or BTR, or create one from nameplate data. |
| `pv_design` | `design` | Simulate one design (with optional PDF/BESS) or revise via `base_run`. |
| `pv_compare` | `compare` | Compare two or more named candidates with optional shared inputs. |
| `pv_run` | `run` | Run a native project variant, a saved run or an artifact. |
| `pv_results` | `results` | Read summary, monthly, hourly, diagnostic or BOM data. |
| `pv_price` | `price` | Apply pricing and/or BESS dispatch to saved results. |
| `pv_export` | `export` | Export Markdown, CSV, PDF, native files or ZIP. |
| `pv_verify` | `verify` | Check artifact integrity or recompute engineering results. |

## Engineering boundaries

The eight packages divide responsibilities among `domain` (immutable values), `intake` (documents and direct inputs), `modeling` (geometry and electrical limits), `native` (PVsyst and the Rust kernel), `decision` (comparison and pricing), `delivery` (reports and verification), `surface` (requests and responses) and `extensions` (optional maintenance BESS and basic BOM).

Seven internal records connect the stages. `EvidenceLedger` collects sources, `ProjectSpec` defines the physical plant, `ConstraintPolicy` defines study criteria and `ModelPlan` records the solution. `NativeReceipt` records the actual run, `Adjudication` describes its outcome and `StudyArtifact` packages the study. Cargo owns the distribution version independently of the kernel ABI and engineering semantics.

## Offline development checks

Use Python 3.12. The [guardrails](docs/v2/guardrails-policy.json) enforce package boundaries, function limits, zero cycles and machine-format-only regular expressions. The SDK listing has a 15,000-byte target, an 18,000-byte ceiling and a maximum schema depth of 8.

```powershell
python -B -X utf8 scripts/arch_report.py --strict-prose
python -B -X utf8 scripts/run_tests.py --suite unit --workers 1
```
