# V2 engineering contract for v0.240.0

The product covers fixed-tilt, single-axis tracking and east-west dome ground arrays and conventional commercial and industrial roofs. Use the tagged v0.109.0 product only as an external reference. The [migration guide](migration-guide.md) maps its 34 tool names to current work. [Interface notes](w2-interfaces.md) specify Python ownership.

## One registry, 11 operations

MCP, the Python registry and the CLI share strict requests and one study service. Use workspace files, model names and short study or run names. This is a zero-hash interface. Internal integrity data stays inside the system. A design, comparison or native run is one call. Pass `preview_only=true` to check inputs without a simulation. There is no second execution step.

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

## Requests

Unknown request fields, duplicate JSON keys and non-finite numbers are invalid. The CLI accepts a single JSON object with `--json -` or individual flags derived from the request schema. Convert underscores to hyphens for flags. Repeat `--paths` or `--candidates` for each item. Pass nested objects as JSON. The `mcp-serve` entry point starts the transport.

* **Status and discovery.** Status takes no fields. Catalog accepts `kind` (default `components`, or `modules`, `inverters`, `batteries`, `sites`, `projects`, `variants`), `query`, `project`, `source` (default `all`, or `workspace`, `pvsyst_user`, `pvsyst_builtin`), `limit` (50) and `offset` (0). Use `sites` for local weather. An empty equipment search includes a `hint` about finding the manufacturer’s datasheet. Inspect accepts a nonempty `paths` array of relative file names.
* **Components.** Specify `kind` as `PAN`, `OND` or `BTR` and `action` as `inspect` with a `source`, or `create` with a `nameplate` object. A new file may have a `destination`. For PAN files, `nameplate.iam_mode` accepts `FresnelAR` (default) or `Fresnel`, `nameplate.iam_profile` overrides the glass curve with 2 to 9 `[angle, factor]` pairs, and optional `rel_eff_200_pct` or `iec61853_matrix` enables Rust single-diode calibration. For OND files, optional three-voltage curves (`three_voltage_*`) and thermal derating (`tp_nom_c`, `tp_max_c`, `tp_lim1_c`, `p_lim1_kw`, `tp_lim_abs_c`, `p_lim_abs_kw`) plus `effic_euro_pct`, `p_seuil_w`, `night_loss_w` and `tan_phi_min`/`tan_phi_max` are supported. Keep electrical ratings, operating conditions, units and missing values distinct.
* **Simulation fields.** Design, comparison and native run accept optional `study_id`, `pricing`, `preview_only` (false), `request_id`, `pdf` (`true` defaults to Chinese `zh`, or `{"language": "zh"|"en", "pages": [...]}` generated in the same simulation pass) and `bess` (post-dispatch AC/DC BESS evaluation or multi-candidate screening). Reuse a request identifier only for the same inputs. Never automatically retry a failed native start.
* **Design.** Supply `design` and optionally `base_run` to start a child from a saved run. Design inputs include `family` (`fixed_ground` or `ci_roof`), `site`, `weather` (local `.MET`/`.CSV`/`.EPW`/TMY3 or online `{"provider": "pvgis_tmy"|"nasa_power"|"open_meteo"}` cached under `.pvsyst/weather_cache/`), `module`, `inverter`, `geometry` (one plane or a list, with optional `orientation`, `spacing_x_m`, `spacing_y_m`, `parapet_height_m`, `mounting`, `tracking`, `dome` and `electrical_shading`), `obstacles` (3D buildings, walls, trees or triangle meshes in ENU metres), `horizon` (`points_deg`, `dem` or `{"provider": "pvgis"}`), `bifacial`, `subarrays` (heterogeneous multi-PAN/OND subarrays with optional shared-inverter `inverter_group`), `storage` (native PVsyst AC-bus grid storage `self_consumption`/`peak_shaving`/`power_shift`/`weak_grid` with `.BTR` or default LFP), `wiring`, `target_kwp`, `total_quantity`, `export_limit_kw`, `approved_capacity_kw`, `losses` (DC wiring/mismatch, scalar or monthly `albedo` and `soiling`, `u_const`/`u_wind`, `lid_loss`, `module_quality_loss`, `ac_wiring` and MV/HV `transformers`), `temperatures`, `load` and `documents`. Only supply fields needed for this study. Use measured physical limits when available.
* **Comparison.** Supply at least two `candidates`. Each has a `name` and exactly one of `design` or `run_id`. Use `base` for shared design inputs and change only the parameters under study. Use `objective` of `energy` (default), `year1_revenue`, `npv` or `incremental_npv`. Identify a baseline using `reference` where needed. Never substitute energy ranking for a missing price basis.
* **Native run.** Select the native inputs through `project`, `variant` and `year`, a saved `run_id`, or an `artifact`. The service resolves the input and checks physical feasibility.
* **Saved results.** Results, pricing and export each take exactly one of `study_id` or `run_id`. Results supports `view` of `summary` (default), `monthly`, `hourly`, `diagnostics` or `bom` (with optional `routes` for 3D Manhattan cable routing), a nonnegative `offset` (0) and a positive `limit` (50).
* **Pricing.** Supply `pricing` (an object such as `{"currency":"CNY","export_rate":0.42,"cost_per_w":3.1}` or relative JSON path) and/or `bess` (post-dispatch BESS evaluation or screening sweep). Rates are per kWh. Reuse saved intervals without relaunching PVsyst. One Python settlement engine handles prices, NPV, project `irr_pct` and `lcoe` for all delivery views.
* **Export and verification.** Export selects `format` from `markdown` (default), `csv`, `pdf` (read-only export of saved official PVsyst PDF), `native` and `zip`, with an optional new `destination`. Verify takes an `artifact` and `mode` of `integrity` (default) or `recompute`. Distinguish file integrity from engineering recomputation. Neither operation requests a fresh native simulation.

## Inputs, origins and conclusions

Search local equipment and weather with `pv_catalog` or read files with `pv_inspect` before asking for data. Ask only about remaining physical gaps that prevent calculation. Use explicit engineering assumptions when reasonable. A roof study can proceed without a roof section drawing. Record unresolved structural questions and grid conditions as risks.

Every response includes a `provenance` object. Explain each of its three groups separately and report the top-level `unverified_items` list alongside them.

| Public group | Internal origin | Meaning |
|---|---|---|
| `facts` | `document_fact` | Values observed in a named source, with units and context |
| `assumptions` | `user_assumption` | Engineering choices and values supplied directly for the calculation |
| `defaults` | `system_default` | System choices, including named defaults and derived inputs |

For example, an explicit zero export limit requires zero export. When the limit is absent, record the absence of an additional cap as a default and flag the grid constraint for verification. Keep approved capacity separate. Check equipment identity, dimensions, voltage, current, MPPT topology, weather alignment and saved-model readback. Preserve installed wiring when reconstructing a plant. Keep a revision separate from its parent.

A completed single design returns `status="ok"` and exits the CLI with code 0. Comparisons distinguish verified scores, ties, incomplete candidates and missing observations. A verified zero clipping loss is an observation. Missing channels and inconsistent readings are separate errors. Check the requested SFI variables, units, timestamps, calendar, coverage and finite values. Screening never creates a native result.

A malformed request returns `status="invalid"` and all available field errors. A service failure returns `status="error"`. Each error carries `code`, `stage`, `field`, `message` and `retryable`. MCP sets `isError` for both statuses. The CLI exits with 0 for a successful preview, 2 for invalid requests, 4 for errors and 3 for other outcomes. Protect local paths and keep tracebacks out of responses.

## Seven internal records

The domain owns immutable, independently versioned records. Validate at construction and decoding. Supporting values such as `DirectDesignSpec`, `InputProvenance` and `PricingSpec` do not create additional wire roots.

| Record | Responsibility |
|---|---|
| `EvidenceLedger` | Sources, revisions, structured observations, conflicts and extraction gaps |
| `ProjectSpec` | Site, physical intent, components, topology and lineage |
| `ConstraintPolicy` | Study criteria, candidate names, objective, tolerances and required observations |
| `ModelPlan` | Solved geometry, strings, inverter assignments, losses and feasibility |
| `NativeReceipt` | Runtime, dependencies, actual attempts, saved model and measured intervals |
| `Adjudication` | Single outcome and supporting engineering findings |
| `StudyArtifact` | Study inputs, candidate results, settlement, decision and asset inventory |

Keep private state in `.pvsyst/studies/<study_id>/`. Workspace inputs and outputs stay within the root. Reject traversal, reserved Windows names, symbolic links, junctions and conflicting writes. Accept regular hard-linked files and cloud placeholders. Publish staged files atomically where hard links are supported. Otherwise create the destination exclusively and remove incomplete writes on failure. Content identities for source bytes, native inputs, saved results and archive checks are internal. Receipts bind content without claiming a digital signature.

## Surface gates

Measure the complete SDK `tools/list` result as compact UTF-8, including metadata. Target 15,000 bytes, reject more than 18,000 bytes or schema depth above 8, and require exactly 11 tools. Scan schemas and server instructions for retired procedural fields. Exercise a direct roof study, a tilt comparison, catalog discovery with component creation and tariff-only pricing. Preserve the three origin groups and risk list through both transports without exposing full internal digests.

## Eight-package dependency law

The eight packages are `domain`, `intake`, `modeling`, `native`, `decision`, `delivery`, `surface` and `extensions`. Arrows identify permitted project imports. Same-package helpers still obey acyclicity. The more specific native boundary wins. Only `bootstrap` wires extensions. `__main__` enters via `bootstrap`. The root `__init__` is inert.

```text
bootstrap     -> surface, service, native.session, extensions
surface       -> service, domain
service       -> verify, intake, modeling, native.session, decision, delivery, domain
verify        -> intake, modeling, native.session, decision, delivery.integrity, domain
intake        -> domain, native.codecs
modeling      -> domain, native.kernel
native.session -> domain, native.codecs
native.codecs -> domain, native.kernel
native.kernel -> compiled _core_rs only
decision      -> domain
delivery      -> domain
extensions    -> domain, decision, native.kernel
domain        -> standard library only
```

Native owns byte-only component decoding. The kernel exports 27 core functions, three storage functions and basic BOM Manhattan routing, plus `TerrainGridIndex`. The kernel uses `KERNEL_ABI = 1`. Cargo owns the distribution version independently of the kernel ABI and engineering rules. Extensions are opt-in maintenance only. Delivery uses five read-only modules (`views`, `render`, `manifest`, `archive` and `integrity`). Include verified alternatives in handover packages. Omit fabricated runs for screened candidates.

## Gates

Run `python scripts/arch_report.py --strict-prose` under Python 3.12. This permanent AST check treats prose violations as errors. Production code must never infer engineering facts or restrictions from natural-language regular expressions, keyword lists or substring tests. Regular expressions are limited to approved machine formats. Intake may extract text and match exact citations. Downstream decisions depend on typed claims, diagnostic codes and the prohibited uses in `TypedDiagnostic`. Downstream code must never parse raw prose, quotes or diagnostic messages.

Freeze external references, classification, contracts and tolerances. Require seeded guard failures, domain negative controls, tiered discovery and compiled kernel parity. Validate extraction, numerical primitives and native codecs. Demonstrate as-built ground reconstruction and new roof design on PVsystCLI 8.1.7.49382 with clean replay. Cover remaining purposes, revisions, pricing, comparisons, extension parity and historical regressions.

Before promotion, resolve all pending items and verify Windows release provenance. Test the installed Windows wheel offline, live and with an independent receiver at the same commit. Then run eight new blind cases fixed in advance. Historical cases cannot count toward those eight.
