# V2 engineering rules

Read `docs/v2/v2-contracts.md`, `docs/v2/guardrails-policy.json` and `docs/v2/capability-ledger.json` before writing code. The owner of integration controls those files. Do not weaken checks, add exceptions, invent packages or restore compatibility adapters. Use the tagged V1 product as an external reference only.

Use isolated temporary workspaces and stdlib `unittest`. Keep reusable fixtures in `tests/support`, never import another test. Run focused checks first, then `python scripts/arch_report.py` under Python 3.12 and `python scripts/run_tests.py --suite unit` or `--suite integration` once the foundation is available. Native live runs require explicit authorization and one process per Windows profile. Never commit machine paths, credentials, owner evidence or native builds.

Do not publish, tag, push or update main during foundation work. Keep Windows release provenance and installed-wheel verification gates for cutover. Cargo owns the distribution version after kernel migration; kernel ABI and engineering semantics are independent.
