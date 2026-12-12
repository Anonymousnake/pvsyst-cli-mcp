# Physical network design

Use `pvsyst_simulate_design` with `spec.network`. Specify a primary PAN/OND pair in `module` and `inverter` or enable exact equipment matching in `design_sources`. Do not supply a template, `subarrays`, uniform `wiring`, edits or a second sizing envelope. Use `verbose=true` to see every named circuit and uncertainty. For read-only network inspection set `design_sources.inspect_only=true` with a schedule and `dry_run=true`.

The following example assumes compatible equipment, two MPPTs with two input connectors each, two fixed planes and previously prepared site and weather files. Replace the names, angles, ratings and temperature assumptions with the evidence for the installation.

```json
{
  "spec": {
    "new_project":"Warehouse.PRJ", "year":2024, "purpose":"as_built",
    "module":{"file_name":"Module600.PAN"}, "inverter":{"file_name":"Inverter50.OND"},
    "weather":{"mode":"existing","sit_name":"Site.SIT","met_name":"Station.MET"},
    "auto_sizing":{"voltage_standard":"IEC","min_ambient_c":-10,"min_operating_c":0,"max_operating_c":65},
    "network":{
      "fixed_planes":[{"tilt":15,"azimuth":-85},{"tilt":15,"azimuth":85}],
      "inverters":[{"id":"A","ac_meter_id":"M1","required":true}],
      "zones":[
        {"id":"East","orientation_id":1,"module_count":38,"allowed_string_lengths":[19],
         "strings":[{"id":"E1","inverter_id":"A","mppt":1},{"id":"E2","inverter_id":"A","mppt":1}]},
        {"id":"West","orientation_id":2,"module_count":20,"allowed_string_lengths":[20],
         "strings":[{"id":"W1","inverter_id":"A","mppt":2}]}
      ],
      "mppt_max_operating_current_a":30,"mppt_max_short_circuit_current_a":34,
      "rating_reference":"Illustrative manufacturer input ratings, replace before use"
    }
  }, "dry_run":true, "verbose":true
}
```

## Sources and constraints

- To fill the zones from documents, name the source groups exactly like the zone IDs. For example, a CSV row `East,38,19,15 deg,-85 deg` under `group,module count,modules per string,tilt,PVsyst azimuth` and `Group East | String E1 -> A/MPPT 1` in a drawing transcription supply an inventory, orientation and endpoint. Include the other strings and the West group. Plane IDs are assigned in zone order if every group has both angles. If a drawing shows only some endpoints, put those in `strings` explicitly rather than declaring a complete diagram.
- `module_count` locks the number installed. `available_slots` bounds placement and can leave unused positions. `string_count` locks the number of strings. Use `allowed_inverter_ids` or `ports[].zone_ids` to restrict connections. Port overrides can disable a port or limit `max_inputs`, `max_operating_current_a`, `max_short_circuit_current_a` or `max_dc_kw`. The electrical checks include temperature, IEC or UL limits, hardware current and input caps. An MPPT can parallel only equal-length strings of one orientation. Placements within the same zone remain interchangeable unless explicitly labelled.
- A `combiner_id` on a string replaces its direct endpoint. Each entry in `combiners` requires an ID, inverter ID, MPPT, `max_inputs`, `max_voltage_v`, `max_operating_current_a` and `max_short_circuit_current_a`. An active box consumes one connector and contributes all its input currents. The mapping records terminals. Native subarrays represent the resulting electrical groups. Cable resistance requires separate evidence.
- `as_built` keeps the declared capacity. Ambiguity, incomplete search and infeasible native projection stop execution. For `new_design` use a capacity goal or zone inventory. Ranking uses capacity gap, active inverter count, DC/AC ratio and voltage margin. The default search budget is 250,000 work units per circuit, adjustable up to 2,000,000. A truncated ranking is explicitly provisional. Check `design_facts.network_summary` and `design_facts.networks[].search` before copying the preflight digest to `expected_design_digest`.
- One project supports up to 32 native subarrays. For `ground_sheds` and `ground_tracker` bind zones to existing ground orientations. For fixed arrays, up to eight planes are available. `network.additional_circuits` accepts distinct equipment fleets with their own `pan_name`, `ond_name`, `zones`, `inverters`, ratings and optional circuit `target_dc_kw`. `primary_dc_kw` targets the first circuit. A combined target is checked after independent sizing. Circuit identifiers cannot collide. Separate equipment circuits cannot share a physical inverter.

## Unused inputs

PVsyst 8.1.7 rejected a shared configuration using two of three declared hardware inputs in a native run. The solver keeps the physical map and blocks such a native projection. An explicit fixed-plane `active_input_equivalent` can name a second workspace OND and its `basis`. Only `NbMPPT` can change. The active count must match all used inverters in that circuit. The physical limits remain in force. Record why the equivalent is appropriate for this inverter. The software never edits the original equipment, generates a replacement, or certifies equivalent efficiency. An ordinary shared circuit with all ports in use requires no substitute.

## Checking meter coverage

The returned `native_meter_coverage` identifies IDs that cover the entire native export. In `pvsyst_read_results.meter_comparison`, provide the annual JSON filename as `scope_manifest` and matching `simulation_scope` and `meter_scope`, e.g. `{"kind":"ac_meter","id":"M1"}` at `boundary="inverter_ac"`. Local coverage requires a matching completed simulation, saved readback, CSV SHA-256, equipment ledger and boundary. The check binds local artifacts and does not authenticate the external meter. A partial branch needs an independent native export. Never divide project totals by the number of strings or inverters. Existing project-level comparisons remain available.
