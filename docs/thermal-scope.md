# PV array temperature: what the native run establishes

An explicit `losses.UFactor` and `losses.wind_factor` (or the corresponding
`loss_model.u_factor` and `loss_model.wind_factor`) select the grid main-array
fields `UFactor` and `UVFactor`. They are **heat-transfer coefficients**, not
a prescription for the numerator of a temperature equation. The supported pair
uses 0.001 resolution, Uc in 15–100 W/(m² K) and Uv in 0–50 W/(m² K)/(m/s).
Supply both, including an explicit zero if intended. A missing wind field is
not read back as zero. The legacy Uc-only synthesis path has 0.1 resolution.

The variant readback proves storage, not the response. `wind_thermal_check`
separates raw hourly observations, weather/input binding and (when supplied)
an isolated, same-weather zero-Uv control. A verified control demonstrates
directional cooling and electrical response only. Neither that comparison nor
an explicit zero establishes wind invariance, temperature-law equivalence or
engineering approval. Missing evidence stays unverified.

## Hourly engineering screen

Use one continuous local hourly year. `TArray` and `T_Amb` are in °C, their
difference in K, `WindVel` in m/s, `GlobInc` (incident front POA) and `GlobEff`
(effective after optical losses) in W/m². Do not substitute horizontal irradiance,
energy totals, or height-adjusted wind for the specified exposure. For incident
POA ≥500 W/m² with positive effective light the profile reports the mean of
hourly `(TArray - T_Amb) * (Uc + Uv * WindVel) / G` on **both** bases. These
apparent fractions are not fitted coefficients. Zero-effective-light rise is
reported separately. The threshold selects observations, not a pass tolerance.

- For a prescribed net heat fraction `f`, evaluate `ΔT = f G / (Uc + Uv v)`
  on the specified plane. If conversion and absorption are already included in
  a single effective coefficient, use `f = 1` and no extra correction. Never
  rescale the native pair to force equality. There is no automatic owner-law
  selection or compliance inference from the native pair.
- A law `ΔT = α G (1 - η) / (Uc + Uv v)` needs the specified absorptance and
  operating module efficiency **before** array losses, not STC efficiency or
  inverter output. For a bound single front-only array the conditional screen
  uses PAN `Absorb`, `LargApp × LongApp` times the wired module count for area
  `A` in m², and `α (GlobEff - 1000 EArray / A) / (Uc + Uv v)`. This is an upper
  bound only if native array DC in kW does not exceed pre-loss module DC and
  the area, irradiance and interval definitions match. Gains, rear irradiance,
  mixed planes and other incompatible boundaries invalidate that inference.

Residuals are observed rise minus the reference, without clipping. Rising and
falling effective irradiance can show different signs. Thermal storage, averaging
and rounding can break an instantaneous relationship between hourly values;
the pattern alone does not identify the native algorithm. Resolve discrepancies
against the specified timing, module and meteorological evidence before accepting
the model. Never replace exported temperatures or energy. `EArray`, `EOutInv`
and `E_Grid` are distinct native boundaries, not owner net settlement.
