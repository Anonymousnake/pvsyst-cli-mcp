# V2 engineering contract — 0.200.0

This is a breaking design, not a V1 adapter. Fixed-tilt ground and conventional C&I roof are equally supported for as-built reconstruction, new design and authorized revision. The reference is the published `pvsyst-cli-mcp==0.109.0` at `b5f85863b9e6b8333a49f64c3e06bb5a9c32f20f`, not a runtime dependency. See the [capability ledger](capability-ledger.json) and [machine-readable limits](guardrails-policy.json). A pending entry is a verification obligation, not a claim of support.

## Seven records, exactly

`domain` exposes these names. Each record is independently schema-versioned, frozen, value-comparable, deeply immutable and validated at construction and decoding. No mutable descendants, hidden mutable defaults, live paths/handles, untyped extension bags, non-finite numbers or ambiguous duplicate keys. Copy or reject mutable input, including containers inside tuples. Use typed tuples, finite scalar units and frozen values. Reject unknown tags, incompatible schemas and missing decision evidence; never silently promote an unverified value. The following are the required semantics; derived IDs may be properties.

| Record | Authoritative content |
|---|---|
| `EvidenceLedger` | Source identities, revisions, digests and extraction semantics; candidate facts, choices, resolved references, conflicts, derivation dependencies, gaps, holds, evidence and ledger IDs. |
| `ProjectSpec` | Ledger binding, site, family, purpose, equipment identities, geometry and physical intent with cited fact IDs, typed wiring, parent lineage and holds. |
| `ConstraintPolicy` | Scope, locked fields, authorized changes and citations, required evidence, budget and allowed candidates, any independent zero-loss basis, holds. |
| `ModelPlan` | Physical spec binding, solved planes and equipment inventory, strings, physical inverter and MPPT assignments, wiring, losses, required observations, feasibility findings, holds and model ID. |
| `NativeReceipt` | Model and compiled plan, original/effective request hashes, runtime, attempt journal, dependency and result digests, actual saved-model observations, interval coverage, verification findings, holds and run ID. |
| `Adjudication` | Sole conclusion: typed outcome, scope, evidence requirements, permitted uses and mandatory claim-level holds. |
| `StudyArtifact` | Sealed request, authorized plan and candidate set, policies, receipt bindings, budget usage, settlement, adjudication, asset inventory and study ID. No second verdict. |

Supporting values are not competing records. `CandidateFact` binds ID, original locator, source/revision, field, raw and normalized value, unit, model/column, condition, applicability and scope. `FieldSpec` registry fixes key, value type, canonical unit, bounds, aliases, allowed scopes, conditions, tolerance, authority and conflict policy. Keep operating current distinct from short-circuit current, MPPT count from terminals, approved capacity from export limit, and local quantities from totals.

`ConflictRecord` preserves code, candidates, affected actions and remedy. `EvidenceChoice` records eligible candidate, scope, cited authority, rationale and superseded decision. Only explicitly selectable alternatives can be arbitrated. Preserve equivalent citations. Missing identity, coverage, incompatible units, safety, grid authority, installed contradictions or mandatory readback cannot be waived. A missing commercial fact need not block a physical run.

`InstalledWiring(topology, supporting_fact_ids)` is never optimized. `ProposedWiring(topology, authorization_ids, parent_topology_id)` shares the topology type, not the authority. New proposals require authority; a revision creates a separately identified child bound to the parent. No mutation or reinterpretation of an installed base. Reconciliation returns ledger, optional spec and policy. Modeling solves a physical plan; native compilation produces its separate embedded `NativeExecutionPlan` (bindings, materialization, runtime, output contract), not an eighth record.

## Holds and proof

`Hold` has a known code, subject/scope, prohibited uses, evidence references and actionable remedy. `HoldSet` is mandatory, immutable, deduplicated and monotone under union. Uses are `launch`, `compare`, `recommend`, `construct`, `quote`. Unknown or missing restrictions fail closed. Keep raw evidence; never discard a hold on reuse. A review label alone is not a recommendation veto. No manual override of evidence requirements.

Use a closed discriminated outcome in this precedence: `Withheld(required_evidence)` > `NeedsVerification(missing, remaining_budget)` > `Tie(candidate_ids, uncertainty)` > `Recommended(selected_id, scope, margin)`. Only the last type has `selected_id`. Construction must reject a recommendation under an applicable recommendation hold, even if assembled directly. Never select outside the authorized verified feasible set or on a screening estimate. A material hold on any feasible submitted challenger applies to the comparison. Missing verification, exhausted budget and uncertainty ties never produce a winner. Only documented hard infeasibility permits exclusion; a subset requires independent prior authorization. Construction and quotation are independent.

* D3: distinguish observed zero, missing and inconsistent. A requested, correctly bound `IL_Imax` or `IL_Pmax` of zero with positive denominator is verified zero. A claim requiring loss stops before spending with `baseline_loss_not_observed`; only a cited independent `zero_loss_comparison_basis` bound before approval permits comparison regardless of clipping. Never infer a positive loss or substitute `EGrdLim`. Missing channel/SFI → `required_channel_missing`; negative loss, invalid denominator or irreconcilable totals → `inconsistent_results`. Infeasible rows never receive launch IDs.
* D5: require documented roof sections or explicit study-only authority for the selected planes. Missing authority returns the precise remedy before launch. Sensitivity-only evidence carries recommendation, construction and quotation holds through receipts, reuse, study, all projections and replay. Keep the numbers; never advertise a winner.
* `OutputContract` drives both SFI selection and validation: source binding, required variables, units, calendar, cadence, aligned timestamps, coverage and finite samples. Mapped `WindVel` requires exactly one `viWindVel` and strict `WindVel` m/s readback; no automatic wind otherwise. No per-route selection or skipped verification.

## Identity and execution

Use SHA-256 of domain-separated canonical UTF-8 data (sorted keys, deterministic finite numbers, stable ordering for sets, preserved sequence order, no machine paths). Version the parser, rules, solver, compiler, output semantics, settlement and adjudicator independently of the package release. Avoid self-referential digests.

* `evidence_id` binds source manifest, bytes, revisions, extraction settings, parser/codec versions, facts and diagnostics. `ledger_id` additionally binds purpose, scope, authority, choices, rules and resolutions. Accept exactly one of sources or evidence ID; revalidate in the authorized workspace and reject stale dependencies, never auto-refresh.
* `model_id` binds resolved physical inputs, equipment digests, topology, geometry, losses and physical solver semantics. `run_id` binds model, native materialization and dependencies, build fingerprint, kernel ABI, output contract, execution semantics, attempt and actual observations. Neither includes study-only commercial terms.
* `plan_sha256` covers ledger, policy, changes, candidates, budget, authority, model, build and output requirements. `study_id` binds request, approval, receipt identities, commercial inputs, settlement, adjudication semantics and sealed evidence. Tariff-only edits change study identity, not the physical model or existing receipt. Changing authority invalidates approval.

One workspace session materializes, runs, reads back and seals. Every success has a hash-bound receipt, not a digital signature. Bind PRJ, variants, components, SIT/MET, scene, SFI and transitive inputs. Missing dependencies block verification; restricted redistribution limits replay claims. Preserve failed attempts. Serialize launches per Windows profile, revalidate after queue acquisition, reserve durably before dispatch, count on successful process resume, charge post-start timeouts, and reconcile uncertain launches before retry. Idempotent request IDs cannot change payload. Case spending survives study renames. Design acquires its own baseline; only revision may reuse a verified project/variant/year match. Record acquisition once.

Screening only orders candidates. One Python settlement engine prices verified intervals, including BESS; share tariff/calendar semantics and never price in delivery. `verify.py` rebuilds restrictions from original evidence, manifests and readback before calling the pure adjudicator. Differences fail verification without altering the historical artifact. Acceptance expectations must be independent of production verdict code.

## One registry, sixteen operations

Strict request types and `StudyService` are shared by MCP, Python and CLI. No adapter defaults. CLI is `pvsyst <command>`; no legacy aliases. Measure the complete default tools/list result as compact UTF-8 JSON (target 30,000 bytes, maximum 32,000, schema depth 10). Compact views retain conflicts, evidence IDs, actions, holds, scope and remedies.

| MCP | Command | Responsibility |
|---|---|---|
| `pv_status` | `status` | Runtime, license and native capabilities |
| `pv_catalog` | `catalog` | Projects, variants, components and sites |
| `pv_inspect` | `inspect` | Cited facts, conflicts, saved state and reusable evidence IDs |
| `pv_component` | `component` | Prepare and qualify components |
| `pv_weather` | `weather` | Acquire, bind and validate weather |
| `pv_load` | `load` | Prepare aligned demand |
| `pv_plan_design` | `plan-design` | Ground or roof reconstruction, proposal, sizing and feasibility |
| `pv_plan_revision` | `plan-revision` | Authorized model changes including equipment swaps |
| `pv_plan_comparison` | `plan-comparison` | Freeze candidates, screening, evidence and budget |
| `pv_run` | `run` | One unchanged explicitly authorized simulation |
| `pv_execute` | `execute` | Approve exact plan hash and execute |
| `pv_job` | `job` | Execution progress and accounting |
| `pv_results` | `results` | Retrieve observations, diagnostics and conclusions |
| `pv_price` | `price` | Reprice verified physical results |
| `pv_export` | `export` | Package without another simulation |
| `pv_verify` | `verify` | Audit, integrity, independent reference comparison or isolated replay |

Only unchanged unbudgeted single runs and explicit isolated single replay may launch directly, always with internal plan and preflight. Design, revision, comparison, multi-run replay or budgeted work require preview then `pv_execute` with exact `plan_sha256`. Other operations spend zero starts. Return the conclusion immediately on completion.

## Eight-package dependency law

Arrows are permitted project imports, not required edges. Same-package helpers still obey acyclicity. The more specific native boundary wins. Only `bootstrap` wires extensions. `__main__` enters via `bootstrap`; root `__init__` is inert.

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

Native owns byte-only component decoding. The kernel exports 27 core functions, three storage functions and basic BOM Manhattan routing, plus `TerrainGridIndex`; `KERNEL_ABI = 1`. Cargo owns the distribution version after W1. No Python release lockstep. Extensions are opt-in maintenance only. Delivery has five read-only responsibilities: `views`, `render`, `manifest`, `archive`, `integrity`. Publish `package.json`, `decision.json`, `decision.md`, `decision.csv`, `evidence/`, `runs/<id>/receipt.json`, `runs/<id>/native/` and `SHA256SUMS`. Include verified losers and no fabricated screened runs.

## Gates

W0 freezes external references, classification, contracts and tolerances. W1 requires seeded guard failures, domain negative controls, tiered discovery and compiled kernel parity. W2 validates extraction, numerical primitives and native codecs. W3 demonstrates as-built ground and new roof on real PVsystCLI 8.1.7.49382 with clean replay. W4 covers remaining purposes, revisions, pricing, comparisons, extension parity and historical regressions. W5 requires zero pending items, installed Windows wheel, offline/live and independent receiver checks at one SHA, followed by a separately frozen eight-case exam before promotion. Historical packets never count as new blind cases.
