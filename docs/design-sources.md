# Design evidence and electrical reconstruction

`pvsyst_simulate_design` and `pvsyst_run_house_task` can consume `spec.design_sources`. It accepts up to 12 labelled records with unique IDs. Supply `text` or a workspace-relative `path`. Supported sources include UTF-8 text, Markdown, CSV, layout-aware text PDF with the `pdf` extra, ASCII DXF site/roof layouts, Excel schedules, PNG/JPEG excerpts, PVsyst PRJ and fixed-plane VCx variants, and readable PAN/OND files in their component directories. Source `kind` supports `design`, `single_line`, `schedule`, `datasheet`, `layout`, `grid_approval`, `tariff`, `meter`, `weather`, and `assumption`. Documents are bounded to 8 MiB each, 20 pages per PDF and 300,000 characters combined. Model columns and electrical units must be unambiguous. For scanned pages provide `excerpts` with `page`, `region` and `text`. These are marked as transcriptions. The adapter does not perform OCR or infer arbitrary geometry from a drawing.

## Review and supplement a project bundle

Resolve `spec.design_sources.manifest` and each `sources[].path` from the **PVsyst workspace root**, not from the manifest's directory, the MCP client or the current project. For example, even inside `UserData/brief.json` write `UserData/schedule.csv`, not `schedule.csv` unless the file is at the workspace root. Use existing, regular files with clean relative segments. Do not use absolute paths, `..`, links, junctions or hard links.

| Evidence | Example workspace path |
|---|---|
| Schedule, approval or meter data | `UserData/schedule.csv`, `UserData/approval.pdf`, `UserData/meter.csv` |
| Project and variant | `Projects/Existing.PRJ`, `Projects/Existing.VC0` |
| Native module and inverter files | `ComposPV/PVmodules/Panel.PAN`, `ComposPV/Inverters/Converter.OND` |

Native component sources must be in their respective component folders, not copied into `UserData`. In contrast, `calendar.load_profile_csv` takes a **filename** such as `load.csv` under `UserData`, and `meter_comparison` takes `folder` and `csv_name` separately. A document `path` is not a component selector.

Put a JSON array in `UserData/brief.json`. Paths are relative to the workspace. Each row is data and cannot change the run mode. A manifest can contain up to 12 sources and 1 MiB of JSON. Add supplementary records in `sources` with distinct IDs. The same limits apply across both lists.

```json
[
  {"id":"inventory", "kind":"schedule", "path":"UserData/plant.xlsx", "sheet":"Arrays"},
  {"id":"wiring", "kind":"single_line", "path":"UserData/connections.csv"},
  {"id":"site", "path":"Projects/Existing.PRJ"}
]
```

Call `pvsyst_simulate_design` with this request to inspect the documents without launching PVsyst or writing a project.

```json
{
  "spec": {
    "new_project":"Plant.PRJ", "purpose":"as_built",
    "design_sources": {
      "manifest":"UserData/brief.json", "inspect_only":true, "match_components":true,
      "sources":[{"id":"supplement","text":"Simulation year: 2025"}]
    }
  },
  "dry_run":true
}
```

- Label each source with `stage` (`design` or `as_built`) and `revision` when known. These labels preserve provenance, not precedence. Resolve conflicting drawings explicitly. For **every** located excerpt, including scanned PDFs, first inspect the document without excerpts and copy `sources[].sha256` into that source. If the file changes, inspect and transcribe it again. The digest binds the bytes, not the accuracy of the transcription.
- Use literal table headings such as `group,module count,modules per string` or `group,string,inverter,mppt`. For equal-length strings, `equal string lengths=1` permits an exact division of the module count by the string count. A nonintegral or ambiguous allocation needs clarification. Excel reads the named sheet or up to 16 visible sheets. Formulas and external workbook links are rejected. The limit is 6,001 rows per sheet, 128 columns, 60,000 cells, 32 MiB decompressed.
- `INV1/MPPT1: 2 x 20` describes two strings of 20 modules. A matching pair of individual links corroborates that feeder instead of adding two more strings. Confirm ambiguous or missing port numbers before execution. The delivery file `engineering/assumptions.json` includes `design_facts.fact_index` under `assumptions_and_gaps` to trace decisions and conflicts without disclosing raw source documents. Check `fact_index_incomplete` before relying on the index.
- A declared installed AC capacity differing by more than 1% from the fleet nameplate blocks execution independently of any grid export limit. A sourced design minimum temperature feeds cold-Voc checks; an incompatible explicit value blocks sizing. On roofs an omitted parapet height can be filled from evidence, while an explicit zero cannot.
- Review `design_facts.group_briefs` for multiple groups, then provide `group` to scope the next request. A group can include facts from common documents. `project_input` is an inspection aid. Keep the original bundle in the request to preserve evidence. `inspected` indicates successful extraction. Read `questions` before design preflight.
- For a drawing image, first inspect its path to obtain `sources[].sha256`. Have the client vision model read the image and supply that `sha256` plus `excerpts` with `page=1`, a precise `region` and labelled text. Use one line per connection, e.g. `String S1 -> INV1/MPPT 1`. For a scanned PDF use its actual page number. The adapter verifies identities, quantities and contradictions. A hash binds a transcription to the image but cannot confirm visual accuracy. An unresolved image or scanned single-line page blocks execution.
- PRJ contributes site and weather names. A readable, single-subarray, fixed-plane VCx supplies orientation, native electrical grouping and component filenames. Supply the matching PAN/OND in the workspace. Native grouping describes the model, not a survey of the installed terminals. Keep other engineering choices explicit.
- `match_components=true` checks readable workspace equipment against the manufacturer, complete model and declared ratings. Partial model matches provide candidates for confirmation. The workflow never silently substitutes a regional variant. File references from a variant must match the declared equipment. Unreadable candidates preclude an automatic match.
- `decisions` maps fields to fact IDs. A means a labelled design or schedule entry, B equipment data, C a calculation, D an assumption or transcription and E a blocking conflict or invalid value. Calculations inherit weaker evidence. These labels describe the source, without certifying its accuracy. The `questions` list ranks items by engineering impact (`impact_rank` 1..6), surfaces `top_decision_question` and quantified `conflict_impacts` (including dual AC/DC capacity impact matrices against roof/site DXF area and grid export limits, inverter AC vs grid approval checks, and weather-vs-meter year mismatches), and persists redacted decision ledgers into `engineering/assumptions.json` and `engineering/summary.json` inside handover ZIPs. To resolve an identified discrepancy, add `select_sources` such as `{"tilt":"survey"}`. This keeps all alternatives visible. Assumptions cannot overrule a discrepancy or violate a physical constraint.
- Clear `inspect_only`, run a design preflight and pass its `design_digest` to `expected_design_digest` for execution. Changing a source, manifest, selection or checked equipment invalidates the previous binding. A source can include its expected lowercase SHA-256 to catch edits before planning.

## Inspect a design brief

This example shows a partial design with a known topology. It leaves the actual device identities and weather data to the caller. The response identifies missing inputs. `verbose=true` includes original and normalized values with units, source location, hash, and dependencies for derived quantities. Compact responses include questions, selected equipment, conflicts, topology and a binding hash.

```json
{
  "spec": {
    "new_project": "Plant.PRJ", "year": 2025, "purpose": "as_built",
    "design_sources": {
      "sources": [
        {"id": "sheet", "kind": "schedule", "text": "Module count: 48\nModules per string: 12\nInverter count: 1\nUsed MPPTs: 2\nStrings per MPPT: 2\nDC capacity: 13.2 kWp\nTilt: 35 deg\nPVsyst azimuth: 0 deg"}
      ]
    }
  },
  "dry_run": true, "verbose": true
}
```

Group labels and exact model selectors isolate individual schedules. A conflict with an explicit input stops execution. For conflicting nominal inverter ratings, `inverter_rating_source` selects an explicitly supplied source and retains the discrepancy for review. For a fixed array the design digest includes the document bindings. Changing a source after planning requires a new preview. The ground digest includes the source binding as well. Inspect grouped schedules together and use a selected group for a single-zone project.

### Which quantities and ratings can be used?

`row_id,module_count` describes individual rows, not the project. The detailed facts keep each row identifier and its source cell, even if all counts match. Neither selecting the file nor choosing a group turns those counts into a site total. Provide an independently confirmed total (for example `Total modules: 144`) or complete project wiring. Resolve duplicate or empty identifiers against the original schedule. Do not sum a partial survey to answer a project-level question.

For structured equipment tables, use unambiguous headers, units and exact model selectors (`module_model` or `inverter_model`):

- `Condition,Quantity,Unit,<model columns>`: use front-side STC quantities. Other test conditions and rear gain are not substitutes.
- `Section,Duty,Unit,<model columns>,Basis`: distinguish per-input and per-MPPT current, absolute DC voltage, rated and maximum active power. Apparent power in kVA is not active power in kW.
- `item,manufacturer,model,field,value,unit` with optional source columns: identify `module` and `inverter` rows separately. A rack option does not establish the installed tilt. Units in a field label must agree with the unit column.

Review the bound model, line, column and original units before execution. Resubmit the sources in the execution request; a previous inspection is not an implicit input.

## Search for feasible wiring

Record the module's STC rating in **Wp per module**, the inverter's nominal continuous AC rating (`PNomConv`, `inverter.nominal_ac_kw`) in **kW per inverter**, and maximum AC power (`inverter.max_ac_kw`) separately. Neither maximum power nor apparent power in kVA substitutes for the nominal kW rating. For example, two nominal 50 kW units with a 55 kW maximum each give 100 kW installed AC, not 110 kW. An 80 kW injection approval is a separate `grid_export_limit_kw`, not a third nameplate value. Use `inverter_rating_source` only to identify the evidence for a conflicting **nominal** value, not to change the OND or erase a discrepancy. Check the exact model, voltage and operating conditions before accepting a match.

For a supported single grid design, label the active injection control explicitly, for example `Grid export limit: 100 kW`. An `Approved AC capacity` alone never enables it. If both labels occur, cite separate sources and select the injection source with `design_sources.select_sources.grid_export_limit_kw`, even when the numbers agree. Document order cannot choose a control. Unresolved ratings or limits block execution; the roof house workflow does not apply this control. Verify the saved variant and hourly `E_Grid` separately.

Use this input with `pvsyst_suggest_sizing`. Both files must exist in the local component store. The current limits are illustrative and require a project-specific reference.

```json
{
  "pan_name": "Module275.PAN", "ond_name": "Dual15.OND",
  "voltage_standard": "UL", "min_ambient_c": -20, "min_operating_c": -15,
  "max_operating_c": 75, "min_dc_ac_ratio": 0.80, "max_dc_ac_ratio": 1.2,
  "wiring": {
    "purpose": "as_built", "module_count": 48, "inverter_count": 1,
    "string_count": 4, "modules_per_string": 12, "available_slots": 48,
    "mppt_max_operating_current_a": 33, "mppt_max_short_circuit_current_a": 53,
    "rating_reference": "Example uniform input ratings for two identical ports"
  }
}
```

The same `wiring` object is available under `pvsyst_simulate_design.spec` for a fixed array with explicit component filenames. Put temperatures, voltage standard and ratio constraints in `auto_sizing`. The result identifies the requested target and actual integral capacity. A supplied as-built module count can determine the exact target. With multiple feasible as-built layouts the assistant withholds a recommendation and asks for a discriminating quantity. No project is written until a unique solution is available. `new_design` ranks feasible layouts by absolute capacity error, inverter count, distance from 1.1 DC/AC, minimum relative voltage margin and then series and parallel counts. Up to three solutions are shown including the recommendation. The search is restricted to homogeneous, fully populated hardware, 100 modules per string, 100 parallel strings per port and 10,000 physical inverters. For mixed or uneven loads use [network sizing](physical-network.md) or explicit groups. Combiner counts constrain the possible connections. Individual conductors and terminal maps are not inferred.

For `as_built` simulation, lock the installed PAN and OND and supply the installed wiring, not just a target capacity. A constrained search must preserve the actual string length, module or string count, inverter count and port loading. For rooftop synthesis supply explicit matching `subarrays` or use the existing project and variant. Do not substitute a new layout to make an infeasible installed design pass.

## Drawing coverage and installed equipment

For DXF area facts, select a closed boundary with `dxf_layers.boundary`. If the drawing contains several separate sites, split it or select a layer for just one site. The reported area applies only to that selection. Missing requested layers, invalid boundaries or an unresolved choice between sites block area extraction. Overlapping exclusion zones count once and only inside the boundary. Available plan area is not a module layout.

For `ground_sheds` with a finite 3D scene, `scene_inventory` records the modeled tables, obstacles, module slots and a digest of the native orientation and shading records. In `as_built` mode each orientation must match its wired module count. Spare positions cannot be modeled as installed modules. The saved variant is checked against the planned scene; this does not establish surveyed positions or validate actual shading losses.

When explicitly allowing Generic inverter fallback, check the returned library and component ID. A workspace OND takes precedence over a built-in file with the same name, even if the workspace file fails selection. Do not replace component files between selection and simulation. A Generic fallback is not a verified equipment recommendation.

## CIS modules and wiring loss

An existing `mtCIS` PAN requires an explicit voltage, temperature and current envelope. For a fixed as-built system supply `capacity` alongside `subarrays`, the same explicit target in kWp, and `independent_mppt=false` for a single ordinary input if that is the declared circuit. Automatic silicon coefficients cannot be used for CIS. The sourced builder reports reference-point and low-light fit residuals when data allow. Creating a new CIS PAN remains blocked until its temperature model is supported. Legacy synthesis with no material statement keeps a provisional silicon default, marked `defaulted` and requiring review and acknowledgement before creation. Explicit unsupported material or conflicting citations block synthesis.

`loss_baseline_disclosure.dc_wiring` distinguishes the requested representation from the saved native mode. The direct synthesis path may store an STC percentage as an equivalent resistance calculated at the one-diode maximum power point. The nominal PAN current and voltage can differ from this point. Use `dc_wiring` for an explicit measured resistance. Reported equivalent input values and chronology are engineering evidence, not an independent demonstration of field accuracy.
