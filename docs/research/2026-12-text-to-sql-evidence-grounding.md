# Text-to-SQL research review: evidence and governed semantics

Reviewed December 12, 2026. This is the research log, not a list of implemented
features. See the [October review](2026-10-text-to-sql-review.md) for prior
coverage and the [implementation plan](../plans/next-semantic-catalog-increments.md)
for dependencies and test gates.

**Repository baseline:** `main` at
[c9f622f](https://github.com/sidtitun/sql-semantic-guard/tree/c9f622f087040b2baf7953cd5cc6bc65fa44d38d).
GitHub's configured default branch was older at review time. Nothing in this
review establishes what is deployed in a consuming application.

| Source | What the source supports | Decision for SQL Semantic Guard |
|---|---|---|
| Rao and Gopinath, [Credit Without Context](https://arxiv.org/abs/2612.11688), Dec. 7, 2026 preprint | On a transformed BIRD benchmark, conventional execution match exceeded performance on the transformed data by 10.0 and 2.9 percentage points across two models; for incomplete top-five retrieval the gaps were 40.0 and 14.0 points. The proposed deployment variant failed one trial before passing another. Neither finding transfers directly to this project. | **Evaluate offline.** Replay candidates against the catalog evidence shown in each run. Start with measured fixture relation use alongside result match. Full GEX additionally remaps identifier keys and checks literal provenance; this increment does neither. |
| Zhong et al., [Semantic Evaluation for Text-to-SQL with Distilled Test Suites](https://aclanthology.org/2020.emnlp-main.29/), EMNLP 2020 | Comparing denotations across a distinguishing test suite catches accidental matches that one database can miss. Finite fixtures do not prove equivalence. | **Adopt and expand.** Existing SQLite replay and ordered/set/multiset comparisons already cover the idea in miniature. Add adjudicated counterfactuals for role, grain, and revisions; confirm Postgres-specific semantics in Postgres fixtures. |
| Nascimento et al., [A Text-to-SQL strategy based on large language models and knowledge graphs for real-world databases](https://doi.org/10.1016/j.datak.2026.102580), Data & Knowledge Engineering, July 2026 issue | Conceptual mappings can bridge the gap between a user's terms and the physical schema. The proprietary/Mondial evaluations do not justify predicting gains for another schema. | **Adopt mappings; defer graph infrastructure.** The native catalog already binds business IDs to physical objects. Improve role, grain, and revision contracts without an external graph store. |
| Yin et al., [Probing Ambiguity: Adversarial Intent Resolution for Robust Text-to-SQL](https://aclanthology.org/2026.emnlp-main.2446/), EMNLP 2026 | Evaluation should distinguish genuinely ambiguous questions from complete requests and account for interactions that add information. The benchmark is not a requirement to duplicate its agent setup. | **Adopt ambiguity cases; skip multi-agent runtime.** Measure when to clarify date, metric, or role; require distinct business intents to remain distinct. Keep dialogue application-owned. |
| Google Cloud, [designing custom evaluation metrics in ADK for NL2SQL data agents](https://cloud.google.com/blog/topics/developers-practitioners/designing-custom-evaluation-metrics-in-adk-for-nl2sql-data-agents), Dec. 1, 2026 engineering article | Illustrates evaluating SQL/result behavior separately from presentation. This is a framework example, not independent accuracy evidence. | **Adopt the separation, not the framework.** Keep scoring deterministic and separate from answer wording; no framework port or LLM judge. |
| dbt, [MetricFlow join logic](https://docs.getdbt.com/docs/build/join-logic), living product documentation | Explicit entity types and supported join paths illustrate how a semantic layer can constrain chasm and fan-out joins. Not an accuracy benchmark. | **Use as a design reference.** Validate route, cardinality and grain natively first; later import only constructs with equivalent semantics. |
| Lei et al., [Spider 2.0](https://proceedings.iclr.cc/paper_files/paper/2025/hash/46c10f6c8ea5aa6f267bcdabcb123f97-Abstract-Conference.html), ICLR 2025 | The benchmark spans 632 enterprise workflows. Its broad task scope includes problems that a read-only guard is intentionally not solving. | **Use as scenario inspiration, not a release gate.** Prioritize adjudicated read-only claims-style cases and multi-fixture controls. |

## What this review changed

- **Already covered:** typed intent, a versioned semantic snapshot with a digest,
  deterministic checks for a first slice of direct join fan-out, and an
  adjudicated multi-instance evaluator.
- **First gap addressed:** the evaluator now separates a result match from
  relation evidence coverage. This is an offline measurement over synthetic
  SQLite fixtures, not new logic in `SQLGuard` or a change to live deployment.
- **Next gaps:** explicitly selected role paths, conservation of measure grain
  across multiple child branches, and auditable effective-dated definitions.
  Do not add a runtime model call, vector retrieval, or a new store for this.
- **Keep measuring:** track abstention independently of wrong answers; report
  denominators and unmeasured cases. Do not compare this fixture score directly
  with any paper's benchmark percentage.
