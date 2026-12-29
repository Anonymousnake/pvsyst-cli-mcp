# W2 core interfaces

These are the public boundaries for the eight worktrees, relative to `pvsyst_auto`.
Each signature below names a module, not a package re-export. Argument names,
order, keyword-only markers, defaults and results are contractual. Additional local
helpers are allowed. Unqualified shared types come from `domain`. Seven wire roots
remain; the five new frozen values are inputs, **not** records or verification.
Reject invalid or ambiguous inputs with `ValueError` and a specific remedy/code;
never use zero, a fabricated model, a guessed revision or a default unit for missing data.

## Dependency and test boundaries

The [import policy](guardrails-policy.json) is unchanged, including local, dynamic
and type-only imports. Each worktree builds against this commit alone. Exchange
domain values or bytes, never import another unmerged lane. No private modules,
test-to-test imports, installed product fallback or edits to package exports.
`native.kernel` alone imports the extension. Source unit tests work without the
extension; use lazy kernel imports and test real kernels in an isolated compiled
environment. Exercise failures as well as the happy path. No simulator launch.

* `intake` → `domain`, `native.codecs` only. Use pure coordinates for DXF here.
* `modeling` → `domain`, `native.kernel`. Neither modeling lane imports the other.
* `native.session` → `domain`, `native.codecs`; `native.codecs` → `domain`, `native.kernel`.
  These are distinct guard boundaries. Other `native` helpers can use each other,
  `domain` and `native.kernel`, not `session` or `codecs`. Pass a concrete backend
  into the session, not an import workaround. A façade can consume decoded fields.
* `decision` and `delivery` each → `domain` only, never each other. Delivery uses
  standard library only. `domain` → standard library only. No core → extensions.

## Intake

```text
intake.extract.extract(data: bytes, *, source: Source, kind: str, scope: str) -> ExtractionBatch
intake.pdf.extract_cells(cells: tuple[PositionedCell, ...], *, source: Source, scope: str) -> ExtractionBatch
```

`kind` is `text`, `csv`, `homeruns`, `offer`, `permit`, `roof`, `pdf`, `dxf` or
`commercial`. `scope` is the project subject, not a field's scope enum. Declare
`intake.pdf.PositionedCell(page: int, x: float, y: float, text: str)` with one-based
page, displayed coordinates increasing right/down. Preserve heading, condition, unit
legend and exact cell/line locator. No selection, physical defaults or writes. Verify
input bytes against `source.sha256`; positioned cells refer to the original document.
`ExtractionBatch(sources, facts, diagnostics=())` may contain competing facts and
multiple revisions. Facts cite a source and revision in that batch. Use `FIELD_SPECS`
canonical keys and units; keep raw tokens. For an absent/ambiguous axis, report a
diagnostic rather than asserting applicability. Helpers: `tokens`, `tables`, `text`,
`equipment`, `registers`, `layout`, `commercial` within `intake`.

## Weather and load

```text
intake.weather.extract_weather(data: bytes, *, utc_offset_minutes: int, cadence_seconds: int) -> WeatherSeries
intake.weather.extract_load(data: bytes, *, utc_offset_minutes: int, cadence_seconds: int) -> LoadSeries
native.weather.normalize_weather(series: WeatherSeries, *, latitude_deg: float, calendar: str) -> WeatherSeries
native.weather.station_csv(series: WeatherSeries, *, utc_offset_minutes: int) -> bytes
native.weather.build_met_sit(series: WeatherSeries, *, site: str, latitude_deg: float, longitude_deg: float, utc_offset_minutes: int) -> tuple[bytes, bytes]
native.weather.verify_wind(series: WeatherSeries, readback: IntervalReadback) -> None
```

Use UTC epoch seconds for interval starts and a fixed local standard offset. Source
SHA-256 covers original bytes; the execution weather digest instead binds the actual
MET bytes. Calendar is `gregorian` or `no_leap`; no silent row drops, synthetic gap
filling or timezone shifts. `WeatherSeries` carries GHI/DHI in W/m², ambient °C and
optional m/s; `LoadSeries` carries mean kW. Missing wind is `None`, not calm wind.
Return MET then SIT. Distinguish station input from native output; if a licensed
conversion is required, explicitly block unsupported paths rather than relabel CSV.

## Native codecs

```text
native.codecs.decode_component(data: bytes, *, kind: str) -> NativeComponentSnapshot
native.codecs.decode_sfi_csv(data: bytes) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[float, ...], ...]]
native.pvobject.parse_pvobjects(data: bytes) -> tuple[PVObject, ...]
```

Kinds: `PAN`, `OND`, `PRJ`, `VC0`, `SHD`, `SFI`. Preserve source digest, ordered
`NativeField(path, key, raw)` occurrences and object boundaries. `PVObject` lives
in `native.pvobject`. Never infer `mppt_count` from `terminals_per_mppt`, or operating
current from short-circuit current. Absent optional summary values stay `None`.
CSV result is ordered numeric channel names, corresponding units, then columns in
the same order; do not coerce timestamps to floats. Validate timestamps separately
in the readback path. No paths, catalog access or mutating operations in codecs.

## Native execution

```text
native.session.compile_native_plan(model: ModelPlan, *, dependencies: tuple[Dependency, ...], materialization_sha256: str, runtime: Runtime, output: OutputContract) -> NativeExecutionPlan
native.session.NativeWorkspaceSession(backend: WorkspaceBackend)
native.session.NativeWorkspaceSession.run(self, plan: NativeExecutionPlan, *, request_id: str, original_request_sha256: str, effective_request_sha256: str) -> NativeReceipt
native.outputs.emit_sfi(contract: OutputContract) -> bytes
native.outputs.validate_readback(contract: OutputContract, readback: IntervalReadback) -> None
```

`WorkspaceBackend` is a structural protocol in `native.session`; provide a concrete
implementation in `native.cli` with input bytes, workspace and transport bound by the
caller. One ordered pipeline: compile, `materialize_inputs`, `build_sfi_and_variant`,
`run_pvsyst_cli`, `readback_and_verify`, `seal_receipt`. Helpers: `materialize`,
`variant`, `outputs`, `windows`, `readback`, `receipt`. Use `contract.sfi_variables`
and `contract.validate` as the single source of truth. Validate actual saved bytes,
all transitive dependencies and strict units. Reserve before dispatch; journal failed
attempts, count on resume, reconcile uncertainty before retry. Serialize per profile
and restore it on every exit. Test via isolated fake transport, not a live license.

## Reconciliation and fixed ground

```text
modeling.reconcile.reconcile(batch: ExtractionBatch, intent: ReconciliationIntent, choices: tuple[EvidenceChoice, ...]) -> tuple[EvidenceLedger, ProjectSpec | None, ConstraintPolicy]
modeling.ground.plan_ground_layout(boundary: Polygon, exclusions: tuple[Polygon, ...], *, options: GroundOptions) -> tuple[Quad, ...]
modeling.shading.annual_shading(tables: tuple[Quad, ...], weather: WeatherSeries, *, latitude_deg: float, obstacles: tuple[Triangle, ...]) -> float
```

`Polygon = tuple[tuple[float, float], ...]` in metres. `Quad` and `Triangle` contain
four and three XYZ triples in metres, respectively; annual shading is a fraction.
`GroundOptions` belongs to `ground`. `ReconciliationIntent` belongs to `reconcile`:
require purpose, scope, family, active source revisions, policy budget and allowed
candidates; carry explicit physical intent, planes, equipment, wiring and authority
where available. Do not infer stale revisions by lexical order. Preserve equivalent
citations; restrict unresolved conflicts and gaps even when no spec can be built.
Keep commercial gaps separate from physical launch restrictions.

## Roof, electrical and wiring

```text
modeling.roof.plan_roof_layout(boundary: Polygon, cutouts: tuple[Polygon, ...], *, plane: Plane, options: RoofOptions) -> tuple[Quad, ...]
modeling.roof.roof_holds(ledger: EvidenceLedger, planes: tuple[Plane, ...]) -> HoldSet
modeling.electrical.validate_electrical(spec: ProjectSpec, inverters: tuple[Inverter, ...], *, components: tuple[NativeComponentSnapshot, ...]) -> tuple[Finding, ...]
modeling.wiring.propose_wiring(topology: Topology, *, authorization_ids: tuple[str, ...], parent: InstalledWiring | ProposedWiring | None) -> ProposedWiring
```

`RoofOptions` belongs to `roof`. Use the same geometry conventions as ground.
Plane authority must match the exact plane and cited revision. Missing authority
blocks launch; study-only authority carries all D5 claim restrictions. Separate
tracker count, terminal count and both current limits. Do not mutate an installed
parent. An authorized change produces a child with evidence and parent lineage.

## Decision

```text
decision.diagnostics.diagnose_simulation_csv(data: bytes, *, contract: OutputContract) -> Diagnostics
decision.settlement.settle_columnar_year1(receipt: NativeReceipt, *, schedule: TariffSchedule, load: LoadSeries | None) -> Settlement
decision.screening.screen_candidates(candidates: tuple[ScreeningInput, ...], *, schedule: TariffSchedule, load: LoadSeries | None) -> tuple[ScreeningScore, ...]
decision.adjudicate.adjudicate(plan: StudyPlan, receipts: tuple[ReceiptBinding, ...], *, settlement: tuple[Settlement, ...], uncertainty: float) -> Adjudication
decision.study.next_candidates(plan: StudyPlan, receipts: tuple[ReceiptBinding, ...], *, scores: tuple[ScreeningScore, ...]) -> tuple[str, ...]
```

`Diagnostics`, `TariffSchedule`, `ScreeningInput` and `ScreeningScore` are local
frozen values owned by their named modules (`TariffSchedule` in `settlement`). Only
the settlement engine prices intervals; retain precision until final minor units.
Never infer absent demand. Screening orders, never selects. Use verified evidence
only, D3 pre-spend checks (including W1 `StudyPlan` construction), full feasible-set
holds and `Withheld > NeedsVerification > Tie > Recommended` precedence.

## Delivery

```text
delivery.views.build_views(artifact: StudyArtifact) -> ReportViews
delivery.render.render_report(artifact: StudyArtifact) -> str
delivery.manifest.build_manifest(artifact: StudyArtifact) -> bytes
delivery.archive.build_archive(artifact: StudyArtifact, *, assets: Mapping[str, bytes]) -> bytes
delivery.integrity.verify_archive(data: bytes) -> StudyArtifact
```

`ReportViews` belongs to `views`. `Mapping` is the standard library interface; keys
are logical archive member names. Use the [handover layout](v2-contracts.md), keep
sealed inputs sufficient to recover the artifact, and include every verified run.
Reject missing, duplicate, unsafe, unbound or altered content, including changed
projections with recomputed checksums. This checks integrity and consistency, not
authenticity or independent engineering verification. Never derive a second verdict.
