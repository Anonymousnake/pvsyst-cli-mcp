# V2 engineering contract — v0.211.0

V2 supports as-built reconstruction, new design and authorized revision for fixed-tilt ground arrays and conventional C&I roofs. The published `pvsyst-cli-mcp==0.109.0` at `b5f85863b9e6b8333a49f64c3e06bb5a9c32f20f` serves only as an external reference. V2 has no V1 runtime dependency or compatibility adapter. See the [capability ledger](capability-ledger.json) and [machine-readable limits](guardrails-policy.json). Pending capabilities still require verification.

## Seven records, exactly

`domain` exposes these names. Each record is independently schema-versioned, frozen, value-comparable, deeply immutable and validated at construction and decoding. No mutable descendants, hidden mutable defaults, live paths/handles, untyped extension bags, non-finite numbers or ambiguous duplicate keys. Copy or reject mutable input, including containers inside tuples. Use typed tuples, finite scalar units and frozen values. Reject unknown tags, incompatible schemas and missing decision evidence; never silently promote an unverified value. The following are the required semantics; derived IDs may be properties.

| Record | Authoritative content |
|---|---|
| `EvidenceLedger` | Source identities, revisions, digests, extraction semantics, blocks, cited claims, coverage, reviews and assurance. Includes candidate facts, choices, resolved references, conflicts, derivation dependencies, gaps, holds, evidence and ledger IDs. |
| `ProjectSpec` | Ledger binding, site, family, purpose, equipment identities, geometry and physical intent with cited fact IDs, typed wiring, parent lineage and holds. |
| `ConstraintPolicy` | Scope, locked fields, authorized changes and citations, grants, reviewed and accountable uses, disclosure digest, required evidence, budget, allowed candidates, any independent zero-loss basis and holds. |
| `ModelPlan` | Physical spec binding, solved planes and equipment inventory, strings, physical inverter and MPPT assignments, wiring, losses, required observations, feasibility findings, holds and model ID. |
| `NativeReceipt` | Model and compiled plan, original/effective request hashes, runtime, attempt journal, dependency and result digests, actual saved-model observations, interval coverage, verification findings, holds and run ID. |
| `Adjudication` | Sole conclusion: typed outcome, scope, evidence requirements, permitted uses and mandatory claim-level holds. |
| `StudyArtifact` | Sealed request, authorized plan and candidate set, policies, receipt bindings, budget usage, settlement, adjudication, asset inventory and study ID. No second verdict. |

Supporting values are not competing records. `CandidateFact` binds ID, original locator, source/revision, field, raw and normalized value, unit, model/column, condition, applicability and scope. `FieldSpec` registry fixes key, value type, canonical unit, bounds, aliases, allowed scopes, conditions, tolerance, authority and conflict policy. Keep operating current distinct from short-circuit current, MPPT count from terminals, approved capacity from export limit, and local quantities from totals.

`ConflictRecord` preserves code, candidates, affected actions and remedy. `EvidenceChoice` records eligible candidate, scope, cited authority, rationale and superseded decision. Only explicitly selectable alternatives can be arbitrated. Preserve equivalent citations. Missing identity, coverage, incompatible units, safety, grid authority, installed contradictions or mandatory readback cannot be waived. A missing commercial fact need not block a physical run.

`InstalledWiring(topology, supporting_fact_ids)` is never optimized. `ProposedWiring(topology, authorization_ids, parent_topology_id)` shares the topology type, not the authority. New proposals require authority; a revision creates a separately identified child bound to the parent. No mutation or reinterpretation of an installed base. Reconciliation returns ledger, optional spec and policy. Modeling solves a physical plan; native compilation produces its separate embedded `NativeExecutionPlan` (bindings, materialization, runtime, output contract), not an eighth record.

## Source evidence and authorization

The seven records retain schema version 1. The new types in `domain.claims` are immutable supporting values. A ledger retains its original source manifest and facts alongside documents, blocks, extraction gaps, instruments, grants, restrictions, option changes, tariff bands, block dispositions, reviews and typed diagnostics. Older ledgers without the new fields default to `machine_structured`. Older policies grant no uses. Decoding still rejects partial field groups, unknown tags, duplicate keys and missing required fields.

### Inspecting evidence with `pv_inspect`

Use the `action` field to read sources, bind documentary claims or record a review.

1. **`read` (default).** Supply exactly one of `sources` or `evidence_id` and no submission. The optional `view` accepts `blocks`, `facts` or `disclosure`. To continue a page, pass its `next_cursor` as `cursor` with the same `evidence_id`. The service decodes valid `Station.json`, `Tariff.json`, `*.spec.json`, `.PAN`, `.OND`, supported `.DXF` geometry, weather and load CSV files and circuit registers deterministically. These inputs need no manual binding. The service marks their coverage `machine_decoded`. It splits text from `.pdf`, `.txt`, `.md`, `.eml` and general tables into source blocks.
2. **`bind`.** An operator or AI reader submits `bind.v1` with `instruments`, `claims` and `remaining`. Each claim cites an instrument and anchors in `at`. Its `body.kind` identifies a grant, restriction, grid limit, tariff band, option delta or data value (`grant`, `restrict`, `grid`, `band`, `delta` or `datum`). Use `supersedes` for a successor claim. A correction must identify the current `evidence_id` in `corrects` and preserve existing restrictions.
3. **`review`.** Submit `review.v1` against the bound evidence. Independent review covers the exact interpretation and specified uses. [Review without another native start](#review-without-another-native-start) defines when verified receipts can be reused.

Both `bind` and `review` require the current `evidence_id` and exactly one inline `submission` or workspace-relative JSON `submission_file`. Omit `sources`, `project`, `variant`, `view` and `cursor`. The CLI accepts `--submission` or `--submission-file`, or a complete request on stdin with `--json -`. Use the returned `evidence_id` for the next request. All three actions spend zero native starts.

### Anchors and coverage

Each `SourceDocument` has a stable ASCII identifier and a Unicode display name. Preserve the spelling and reject names that collide after NFC normalization and case folding. Each `SourceBlock` identifies its source revision, extracted view, locator, half-open UTF-8 byte range and content hash. Offsets refer to the extracted view, including for PDFs.

Cite a whole block with `{"block": 2}` or an exact passage with `{"block": 2, "quote": "32 kW"}`. Supply a one-based `occurrence` if the quote repeats. The service resolves each `Anchor` to a nonempty byte range and computes the quote hash from the extracted text. Reject missing or ambiguous quotes and partial numbers. A whole-block citation must match the block's range and hash.

Account for every non-whitespace span of every documentary block. Claim citations mark spans `claimed`. For the rest, supply `at`, `state` (`background` or `unresolved`) and `reason` in `remaining`. Instrument citations alone cannot cover omitted text. Reject incomplete coverage. Unresolved text blocks launch. Record extraction gaps separately, including whether they block launch. Report `intake_state` as `needs_binding`, `blocked` or `ready`. Readiness alone grants no permission.

### Authority and scope

An `Instrument` records issuer, role, project, signature, state, revision, dates and citations. Only applicable signed, issued authority can confer a positive grant. Keep each superseded grant or restriction with its original citations. Append the successor with the prior claim ID and the same scope. A missing predecessor, a fork or a cycle invalidates the history. Only current claims can authorize uses. A restriction survives review.

`FactContext` separates the project, subject, equipment, candidate, meter and settlement account. Station facts record latitude, longitude, elevation, UTC offset in minutes, calendar and sample cadence. Survey facts record tilt, azimuth and pitch. Wiring loss and mismatch are fractions from zero to one. Each `TariffBand` records an account, flow direction, currency, rate and applicable time window.

Meter dates include both endpoints. Compare grid values separately by project, meter and direction, with capacity approvals separate from operating limits. Split time at every start and the day after every end. An absent start or end leaves that side open. Every day of controller operation needs a permit. A January–June permit leaves July 1 through December 31 uncovered for a full-year controller, even when the two limits agree.

An `OptionDeltaSpec` binds an authorized candidate to a run, option or survey. Each operation identifies its target. The following table lists the additional operands.

| Operation | Operands |
|---|---|
| `keep` | None |
| `set` | Field and new value, with an optional unit |
| `adjust`, `resize` | Field, distinct numeric old and new values, and unit. Sizes must be positive. |
| `replace`, `add` | Component model, with an optional SHA-256. Modeling requires the digest to distinguish a same-model swap. |
| `transfer` | Distinct source and destination sockets |
| `disconnect` | Optional source socket. The target identifies the string. |
| `register` | Register source ID |
| `lock` | Field |

## Holds and proof

`Hold` has a known code, subject/scope, prohibited uses, evidence references and actionable remedy. `HoldSet` is mandatory, immutable, deduplicated and monotone under union. Uses are `launch`, `compare`, `recommend`, `construct`, `quote`. Unknown or missing restrictions fail closed. Preserve raw evidence and all applicable holds on reuse. Review cannot waive an evidence requirement or remove a restriction.

Apply the first matching outcome in this order (`Withheld(required_evidence)`, `NeedsVerification(missing, remaining_budget)`, `Tie(candidate_ids, uncertainty)`, `Recommended(selected_id, scope, margin)`). Only the last type has `selected_id`. The `Adjudication` constructor rejects a recommendation under an applicable recommendation hold. Never select outside the authorized verified feasible set or on a screening estimate. A material hold on any feasible submitted challenger applies to the comparison. Missing verification, exhausted budget and uncertainty ties never produce a winner. Only documented hard infeasibility permits exclusion. A subset requires independent prior authorization. Construction and quotation are independent.

* **Clipping losses.** Distinguish observed zero, missing data and inconsistent results. A requested, correctly bound `IL_Imax` or `IL_Pmax` of zero with positive denominator is verified zero. Stop a claim requiring loss before spending a start with `baseline_loss_not_observed`. Only a cited independent `zero_loss_comparison_basis` bound before approval permits comparison regardless of clipping. Never infer a positive loss or substitute `EGrdLim`. A missing channel or SFI returns `required_channel_missing`. Negative loss, an invalid denominator or irreconcilable totals return `inconsistent_results`. Infeasible rows never receive launch IDs.
* **Roof evidence.** Require documented roof sections or explicit study-only authority for the selected planes. Missing authority returns the precise remedy before launch. Sensitivity-only evidence carries recommendation, construction and quotation holds through receipts, reuse, study, all projections and replay. Report the numbers without selecting a winner.
* `OutputContract` governs SFI selection and validation of source binding, required variables, units, calendar, cadence, aligned timestamps, coverage and finite samples. Mapped `WindVel` requires exactly one `viWindVel` and strict `WindVel` readback in m/s. Never add wind automatically. No per-route selection or skipped verification.

### Permitted uses

Evaluate `launch` at planning and execution against the authorized scope, approval, holds and start budget. With those checks satisfied, `operator_interpreted` evidence can support PVsystCLI simulations, editable native projects and exact comparisons of verified results.

`effective_permitted_uses` computes `Adjudication.permitted_uses` in a fixed order. It intersects outcome eligibility with `granted_uses` and the assurance requirements below, then removes every use prohibited by a hold. `Withheld`, `NeedsVerification` and `Tie` are eligible only for `compare`. `Recommended` also makes `recommend`, `construct` and `quote` eligible, in that order. Each use, including `compare`, requires its own grant. For independently reviewed evidence, each use beyond comparison must also appear in `reviewed_uses`. Construction and quotation each require matching authority in `accountable_uses`. Adjudication, record validation and archive integrity checks use this same rule.

| Assurance | Compare | Recommend | Construct or quote |
|---|---|---|---|
| `machine_structured` | Grant | Grant | Grant and accountable authority for that use |
| `operator_interpreted` | Grant | Never | Never |
| `independently_reviewed` | Grant | Grant and agreement covering recommendation | Grant, accountable authority and agreement covering that use |

### Review without another native start

When documentary evidence lacks independent agreement for `recommend`, return `Withheld(independent_review_required)` and retain any other reasons. This is a decision about the evidence. Keep the reason out of `NativeReceipt.holds` so the verified results remain available for authorized comparison and later review.

For `pv_inspect(action="review")`, `target_sha256` is the `review-target` fingerprint of `bundle_id`, `claim_set_sha256` and `disposition_sha256`, in that order. Supply `uses`, `method`, `verdict` and `proof_ref` with the target. The host independently authenticates the reviewer and proof. Caller assertions, disputes and incomplete reviews confer no review credit. When decoding an archive, pass independently authenticated attestations to `decode_record` through `trusted_reviews`. Reject a trust assertion without a matching attestation.

`review_lineage_compatible` checks the full prior plan. The updated ledger must be `independently_reviewed`. Apart from the assurance level, the only allowed ledger change is to append one or more trusted `agree` attestations. Preserve earlier reviews, reviewed uses and accountable uses. Each new accountable use must be covered by a newly appended agreement from an engineer or by a new external attestation. An independent agent can confirm interpretation but cannot confer accountability. The source bundle, claims, dispositions, approval terms, grants, approving authority, disclosure, request, baseline, candidate set, physical model IDs, execution inputs and holds must remain unchanged.

For a compatible review, `re_adjudicate_with_review` recomputes the decision and `Adjudication.with_review` checks it against the original verified `NativeReceipt` records, settlements, uncertainty and holds. Preserve restrictions from every feasible candidate and receipt. The evidence, plan and decision receive new identities. Run IDs, launch history and charged starts stay fixed. Re-adjudication requires **zero additional PVsystCLI launches**.

### Verification results

`pv_verify` reports all six dimensions of `VerificationDimensions` separately in `verification`. Each state is one of `passed`, `failed`, `not_checked`, `not_requested`, `unreviewed` or `unavailable`. Passing `archive_integrity` establishes only that the archive matches its manifest. It supplies no evidence of independent review, engineering recomputation or a live replay.

| Dimension | Evidence checked |
|---|---|
| `archive_integrity` | Manifest, inventory and file hashes |
| `source_anchors` | Source revisions, byte ranges and quote hashes |
| `machine_reconstruction` | Reproduction of structured observations and source blocks |
| `documentary_review` | Independent agreement on the submitted claims and dispositions |
| `engineering_recomputation` | Recalculated engineering results, restrictions and decision |
| `native_replay` | Observations from an explicitly authorized isolated replay |

## Identity and execution

Use SHA-256 of domain-separated canonical UTF-8 data (sorted keys, deterministic finite numbers, stable ordering for sets, preserved sequence order, no machine paths). Version the parser, rules, solver, compiler, output semantics, settlement and adjudicator independently of the package release. Avoid self-referential digests.

* `bundle_id` binds the source manifest, documents, blocks and extraction gaps. Binding claims and adding reviews leave it unchanged.
* `claim_set_sha256` binds the bundle, facts, derivations, diagnostics, resolution history, rules, holds, instruments, grants, restrictions, changes and tariff bands. `disposition_sha256` separately binds how source blocks were classified. A review cites these two hashes and the bundle ID. Adding the review leaves all three targets unchanged.
* `evidence_id` binds source bytes, revisions, extraction settings, parser and codec versions, facts, derivations and diagnostics. For structured intake it also binds the bundle, typed diagnostics, instruments, grants, restrictions, changes, tariffs, dispositions, reviews and assurance level. A reviewed study uses the new evidence ID even when reusing the same native receipts. `ledger_id` additionally binds purpose, scope, authority, choices, rules and resolutions. Accept exactly one of sources or evidence ID and revalidate dependencies in the authorized workspace. Reject stale dependencies.
* `model_id` binds resolved physical inputs, equipment digests, topology, geometry, losses and physical solver semantics. `run_id` binds model, native materialization and dependencies, build fingerprint, kernel ABI, output contract, execution semantics, attempt and actual observations. Neither includes study-only commercial terms.
* `plan_sha256` covers ledger, policy, changes, candidates, budget, authority, model, build and output requirements. `study_id` binds request, approval, receipt identities, commercial inputs, settlement, adjudication semantics and sealed evidence. Tariff-only edits change study identity, not the physical model or existing receipt. Changing authority invalidates approval.

One workspace session materializes, runs, reads back and seals. Every success has a hash-bound receipt, not a digital signature. Bind PRJ, variants, components, SIT/MET, scene, SFI and transitive inputs. Missing dependencies block verification; restricted redistribution limits replay claims. Preserve failed attempts. Serialize launches per Windows profile, revalidate after queue acquisition, reserve durably before dispatch, count on successful process resume, charge post-start timeouts, and reconcile uncertain launches before retry. Idempotent request IDs cannot change payload. Case spending survives study renames. Design acquires its own baseline; only revision may reuse a verified project/variant/year match. Record acquisition once.

Screening only orders candidates. One Python settlement engine prices verified intervals, including BESS; share tariff/calendar semantics and never price in delivery. `verify.py` rebuilds restrictions from original evidence, manifests and readback before calling the pure adjudicator. Differences fail verification without altering the historical artifact. Acceptance expectations must be independent of production verdict code.

## One registry, sixteen operations

MCP, Python and the `pvsyst <command>` CLI share strict request types and `StudyService`. No adapter defaults or legacy aliases are supported. Measure the complete default `tools/list` result as compact UTF-8 JSON (target 25,500 bytes, maximum 30,000, target schema depth 8, maximum 10). Compact views retain conflicts, evidence IDs, actions, holds, scope and remedies. Preserve `intake_state`, `assurance_level`, `coverage`, `blocks`, `page`, `disclosure` and `verification` whenever supplied.

| MCP | Command | Responsibility |
|---|---|---|
| `pv_status` | `status` | Runtime, license and native capabilities |
| `pv_catalog` | `catalog` | Projects, variants, components and sites |
| `pv_inspect` | `inspect` | Read sources and blocks, bind cited claims or record a review against a fixed target |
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

Native owns byte-only component decoding. The kernel exports 27 core functions, three storage functions and basic BOM Manhattan routing, plus `TerrainGridIndex`. The kernel uses `KERNEL_ABI = 1`. Cargo owns the distribution version independently of the kernel ABI and engineering rules. Extensions are opt-in maintenance only. Delivery uses five read-only modules (`views`, `render`, `manifest`, `archive` and `integrity`). Publish `package.json`, `decision.json`, `decision.md`, `decision.csv`, `evidence/`, `runs/<id>/receipt.json`, `runs/<id>/native/` and `SHA256SUMS`. Include verified losers and no fabricated screened runs.

## Gates

Run `python scripts/arch_report.py --strict-prose` under Python 3.12. This permanent AST check treats prose violations as errors. Production code must never infer facts, permissions or restrictions from natural-language regular expressions, keyword lists or substring tests. Regular expressions are limited to approved machine formats. Intake may extract text and match exact citations. Downstream decisions depend on typed claims, diagnostic codes and the prohibited uses in `TypedDiagnostic`. Downstream code must never parse raw prose, quotes or diagnostic messages.

Freeze external references, classification, contracts and tolerances. Require seeded guard failures, domain negative controls, tiered discovery and compiled kernel parity. Validate extraction, numerical primitives and native codecs. Demonstrate as-built ground reconstruction and new roof design on PVsystCLI 8.1.7.49382 with clean replay. Cover remaining purposes, revisions, pricing, comparisons, extension parity and historical regressions.

Before promotion, resolve all pending items and verify Windows release provenance. Test the installed Windows wheel offline, live and with an independent receiver at the same commit. Then run eight new blind cases fixed in advance. Historical cases cannot count toward those eight.
