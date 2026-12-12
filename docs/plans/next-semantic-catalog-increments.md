# SQL Semantic Guard: implementation order

Baseline: `main` at
[c9f622f](https://github.com/sidtitun/sql-semantic-guard/tree/c9f622f087040b2baf7953cd5cc6bc65fa44d38d).
This sequence refines [Phase 6](phase-6-semantic-reliability.md) based on the
[December research log](../research/2026-12-text-to-sql-evidence-grounding.md).
Statuses refer to the repo, not an application deployment.

- **Implemented:** 6.1 typed intent (opt-in), 6.2A bound governed definitions and
  direct join/fan-out checks, and the 6.5 smoke corpus plus multi-instance runner.
- **Partial:** 6.2 does not prove role-specific, multi-branch or derived-table
  semantics. 6.5 has 13 smoke cases, not the phase target of at least 100.
- **Not a runtime dependency:** the initial evidence metric needs only the
  existing evaluator. No model calls, cache, retrieval service, or data store.

| Order | Work item and deliverable | Test gate and prerequisite |
|---|---|---|
| 1. 6.5 follow-up | Add optional shown-relation evidence to fixture replay; report raw and evidence-grounded result matches on comparable samples, and unmeasured separately. | Same rows from an unshown relation do not receive grounded credit. Detect out-of-slice reads through CTE/subquery scope; missing and empty evidence differ. Require every declared comparator on every applicable fixture. Existing guard and CLI checks remain unchanged. |
| 2. 6.2B | Give a resolved intent a catalog-bound route ID and lower it to vetted join keys, role predicates and join-type constraints. Distinguish multiple routes to the same physical table. | Two valid roles over the same tables yield different fixture results. Approve the intended route and reject wrong-role, missing-predicate and stale-snapshot candidates in block mode; retain positive controls and warn/off compatibility. Depends on 6.2A. |
| 3. 6.2C | Analyze measure source grain vs output grain and each child branch; recognize explicitly supported preaggregation shapes with one row per declared key. Do not auto-rewrite when proof is unavailable. | Independent one-to-many child branches multiply rows in counterfactual fixtures. Detect unaggregated chasm joins, accept correctly preaggregated branches, and abstain or block protected undecidable shapes according to policy. Exercise null-extension and duplicate controls; run supported Postgres shapes in integration CI. Depends on route model in step 2. |
| 4. 6.9 | Introduce effective-dated business definitions independently of physical schemas. Record definition IDs and versions in validation lineage; replay only cases depending on changed IDs. | Boundary dates resolve deterministically; ambiguous, missing or overlapping revisions fail explicitly. A changed status/metric triggers targeted replay and invalidation; explicit historical runs and unrelated definitions remain intact. Depends on stable governed IDs from steps 2–3. |
| 5. 6.7 | Introduce exact validated-template fingerprints bound to policy, physical catalog, semantic snapshot, resolved role/intent and effective definitions. | Change each dependency independently and prove a cache miss; verify bind values and reauthorization against current policy. No fuzzy-match shortcut. Depends on step 4. |
| 6. Semantic import | Add dbt/MetricFlow mapping behind an optional adapter; report unsupported or lossy mappings rather than approximating them. | Round-trip supported fixtures into the native model; reject unknown role/grain constructs with a diagnostic. Depends on native semantics in steps 2–4. |

**Parallel tracks.** 6.3 clarification can start after the typed intent/fixture
foundation: required unresolved dates, metrics or roles must not release SQL
in block mode; measure excessive clarification as well as misses. 6.8 checked
repair can start independently: accept at most one bounded proposal only when
blocking findings decrease, no satisfied invariant regresses, and a final
deterministic revalidation passes. When adding 6.2/6.9 checks, incorporate them
into repair and template validation. Keep live probing (6.4) out of this
sequence until an explicit use case and independent controls exist.

## Release gates

1. Compare every PR against the existing positive and negative controls:
   `python -m evals.semantic_run`, unit tests, lint, and the existing benchmark
   gate; use the engine integration suite for dialect-sensitive changes.
2. Grow 6.5 incrementally toward the existing 100 reviewed cases, including at
   least 25 ambiguous/unanswerable and 20 counterfactual cases. Reuse synthetic
   data; log oracle revision and isolate disputed labels. Publish sample counts,
   comparator, false-block rate, wrong-answer rate and unresolved cases; do not
   promote a runtime feature solely on a smoke result.
3. Deploy validation changes opt-in: measure off vs warn on adjudicated
   results first, then use block for supported high-risk shapes. Preserve
   stable violation codes, fail-closed behavior, least-privilege credentials,
   and the ability to disable a new rollout mode without turning off existing
   safeguards. The evidence metric itself changes no runtime policy.
