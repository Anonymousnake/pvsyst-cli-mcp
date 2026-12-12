# Design evidence and electrical reconstruction

`pvsyst_simulate_design` can consume `spec.design_sources`. It accepts up to 12 labelled records with unique IDs. Supply `text` or a workspace-relative `path`. Supported sources include UTF-8 text, Markdown, CSV, text PDF with the `pdf` extra, and readable PAN/OND files in their component directories. Documents are bounded to 8 MiB each, 20 pages per PDF and 300,000 characters combined. Model columns and electrical units must be unambiguous. For scanned pages provide `excerpts` with `page`, `region` and `text`. These are marked as transcriptions. The adapter does not perform OCR or infer arbitrary geometry from a drawing.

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

Group labels and exact model selectors isolate individual schedules. A conflict with an explicit input stops execution. For conflicting nominal inverter ratings, `inverter_rating_source` selects an explicitly supplied source and retains the discrepancy for review. For a fixed array the design digest includes the document bindings. Changing a source after planning requires a new preview. If the caller needs source locking for a ground project, review the extracted values and bind the explicit ground design separately. Use independent requests per zone.

## Search for feasible wiring

Use this input with `pvsyst_suggest_sizing`. Both files must exist in the local component store. The current limits are illustrative and require a project-specific reference.

```json
{
  "pan_name": "Module275.PAN", "ond_name": "Dual15.OND",
  "voltage_standard": "UL", "min_ambient_c": -20, "min_operating_c": -15,
  "max_operating_c": 75, "min_dc_ac_ratio": 0.80, "max_dc_ac_ratio": 1.2,
  "wiring": {
    "purpose": "as_built", "module_count": 48, "inverter_count": 1,
    "string_count": 4, "available_slots": 48,
    "mppt_max_operating_current_a": 33, "mppt_max_short_circuit_current_a": 53,
    "rating_reference": "Example uniform input ratings for two identical ports"
  }
}
```

The same `wiring` object is available under `pvsyst_simulate_design.spec` for a fixed array with explicit component filenames. Put temperatures, voltage standard and ratio constraints in `auto_sizing`. The result identifies the requested target and actual integral capacity. A supplied as-built module count can determine the exact target. With multiple feasible as-built layouts the assistant withholds a recommendation and asks for a discriminating quantity. No project is written until a unique solution is available. `new_design` ranks feasible layouts by absolute capacity error, inverter count, distance from 1.1 DC/AC, minimum relative voltage margin and then series and parallel counts. Up to three solutions are shown including the recommendation. The search is restricted to homogeneous, fully populated hardware, 100 modules per string, 100 parallel strings per port and 10,000 physical inverters. Mixed or uneven loads require explicit groups. Combiner counts constrain the possible connections. Individual conductors and terminal maps are not inferred.

## CIS modules and wiring loss

An existing `mtCIS` PAN requires an explicit voltage, temperature and current envelope. For a fixed as-built system supply `capacity` alongside `subarrays`, the same explicit target in kWp, and `independent_mppt=false` for a single ordinary input if that is the declared circuit. Automatic silicon coefficients cannot be used for CIS. The sourced builder reports reference-point and low-light fit residuals when data allow. Creating a new CIS PAN remains blocked until its temperature model is supported. Legacy synthesis with no material statement keeps a provisional silicon default, marked `defaulted` and requiring review and acknowledgement before creation. Explicit unsupported material or conflicting citations block synthesis.

`loss_baseline_disclosure.dc_wiring` distinguishes the requested representation from the saved native mode. The direct synthesis path may store an STC percentage as an equivalent resistance calculated at the one-diode maximum power point. The nominal PAN current and voltage can differ from this point. Use `dc_wiring` for an explicit measured resistance. Reported equivalent input values and chronology are engineering evidence, not an independent demonstration of field accuracy.
