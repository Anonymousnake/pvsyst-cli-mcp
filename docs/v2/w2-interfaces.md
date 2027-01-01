# W2 interfaces for v0.240.0

## Public requests and Python dispatch

`surface.registry.OPERATIONS` owns the default tool inventory. The CLI maps commands to the same models as MCP. `StudyOperations` invokes one method on the injected service with the resolved workspace root as its first argument and the validated request fields as keywords. Convert the paths and candidates arrays to tuples at this boundary. The [contract](v2-contracts.md) defines all fields and defaults.

| MCP | CLI | StudyService |
|---|---|---|
| `pv_status` | `status` | `status` |
| `pv_catalog` | `catalog` | `catalog` |
| `pv_inspect` | `inspect` | `inspect_files` |
| `pv_component` | `component` | `component` |
| `pv_design` | `design` | `design` |
| `pv_compare` | `compare` | `compare` |
| `pv_run` | `run` | `run_native` |
| `pv_results` | `results` | `results` |
| `pv_price` | `price` | `reprice` |
| `pv_export` | `export` | `export` |
| `pv_verify` | `verify` | `verify` |

The caller passes ordinary file names, equipment references and short study names. No caller computes a content hash. Public data lives in JSON objects. Always preserve `provenance` with `facts`, `assumptions` and `defaults`. Report `unverified_items` as a separate list even when a calculation succeeds. Return field errors together. Keep the same structured data in the MCP text and structured content and on CLI stdout.

## Dependency and test boundaries

Only `bootstrap` assembles the runtime. The surface imports no native implementation. Unit tests inject an offline service, exercise the SDK and use temporary workspaces. The installed wheel and native runtime have independent verification gates. Keep the eight package boundaries and import directions in [the contract](v2-contracts.md).

## Intake

`intake.inspect_documents(scope, documents)` reads workspace material into an `Inspection`. Preserve source names, raw document blocks, extraction gaps and conflicts. Typed readers handle tables, component files, site data and metering. Free text alone cannot establish a numeric fact. A blank rating remains missing across adjacent model columns.

`intake.prepare_design(design, ...)` combines a `DirectDesignSpec` or `DetailedDesignSpec` with documents, component snapshots and aligned series. `PreparedDesign` conveys inputs, provenance and risks. Use `SiteSpec` for coordinates and local time, `GeometrySpec` and `PlaneMount` for each plane, `DesignFeatures` for 3D obstacles, horizon, bifacial, multi-model `subarrays` and granular physical losses, and `WiringSpec` for string assignments. Keep an explicit zero distinct from an absent value. An unverified roof section appears in the risk list. Only unresolved physical requirements need follow-up.

## Weather and load

```text
intake.weather.extract_weather(data: bytes, *, utc_offset_minutes: int, cadence_seconds: int) -> WeatherSeries
intake.weather.extract_load(data: bytes, *, utc_offset_minutes: int, cadence_seconds: int) -> LoadSeries
native.weather.normalize_weather(series: WeatherSeries, *, latitude_deg: float, calendar: str) -> WeatherSeries
native.weather.station_csv(series: WeatherSeries, *, utc_offset_minutes: int) -> bytes
native.weather.build_met_sit(series: WeatherSeries, *, site: str, latitude_deg: float, longitude_deg: float, utc_offset_minutes: int) -> tuple[bytes, bytes]
native.weather.verify_wind(series: WeatherSeries, readback: IntervalReadback) -> None
```

Use UTC epoch seconds for interval starts and a fixed local standard offset. Retain internal identities for the original source and the actual MET bytes separately. Calendar is `gregorian` or `no_leap`. Reject silent row drops, synthetic gap
filling or timezone shifts. `WeatherSeries` carries GHI/DHI in W/m², ambient °C and
optional wind speed in m/s. `LoadSeries` carries mean kW. Missing wind is `None`, not calm wind.
Return MET then SIT. Distinguish station input from native output. if a licensed
conversion is required, explicitly block unsupported paths rather than relabel CSV.

## Native codecs

```text
native.codecs.decode_component(data: bytes, *, kind: str) -> NativeComponentSnapshot
native.codecs.decode_sfi_csv(data: bytes) -> tuple[tuple[str, ...], tuple[str, ...], tuple[tuple[float, ...], ...]]
native.pvobject.parse_pvobjects(data: bytes) -> tuple[PVObject, ...]
```

Kinds: `PAN`, `OND`, `BTR`, `PRJ`, `VC0`, `SHD`, `SFI`. Preserve source digest, ordered
`NativeField(path, key, raw)` occurrences and object boundaries. `PVObject` lives
in `native.pvobject`. Never infer `mppt_count` from `terminals_per_mppt`, or operating
current from short-circuit current. Absent optional summary values stay `None`.
CSV result is ordered numeric channel names, corresponding units, then columns in
the same order. Do not coerce timestamps to floats. Validate timestamps separately
in the readback path. No paths, catalog access or mutating operations in codecs.

## Native execution

Compile a native plan from the solved model, runtime, dependencies and output contract. A `NativeWorkspaceSession` materializes inputs, builds the SFI and variant, runs one process per Windows profile, reads back saved state and validates every interval. Bind the actual inputs and results internally. Check the attempt journal before resuming uncertain work. Always restore the profile. Use isolated fake transport for offline tests.

## Geometry, electrical constraints and revisions

Use metres for polygons and XYZ coordinates and degrees for `tilt_deg` and `azimuth_deg`. Check boundaries, exclusions, setbacks, table pitch, roof planes, physical inventory, temperature-adjusted voltage, terminal counts and MPPT currents. Shading fractions require aligned weather. Preserve installed connections. A design with `base_run` creates a child and retains the existing run. For comparisons, apply each candidate design to the common base independently or retrieve its saved run.

## Decision and delivery

`energy` uses measured grid energy. Evaluate `year1_revenue`, `npv`, `incremental_npv`, `irr_pct` and `lcoe` from the declared price inputs, calendar, costs and reference where relevant. Keep missing or inconsistent channels separate from measured zero. Report ties and incomplete calculations explicitly. A single completed design needs no competing candidate.

Persist studies under `.pvsyst/studies/<study_id>/`. Use ordinary relative paths for source documents, rate files and export destinations. Publish new files atomically and reject accidental replacement. Results page through saved data. Pricing reuses physical intervals. Delivery renders Markdown, CSV, native files or ZIP without starting a simulation. Verification checks archive integrity or recomputes engineering results. Keep internal integrity identifiers out of the public response.
