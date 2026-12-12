# Semantic fixture evaluation

From the repository root with the project installed, run:

```sh
python -m evals.semantic_run
```

The runner compares the first accepted SQL statement and each candidate
mutation against every fixture listed in an `execution_oracle`. This is an
offline smoke test, not permission to execute generated SQL. The SQL and
in-memory fixtures are checked into the repository, with no live data.

## Relation evidence

Optionally add `"shown_relations": ["orders"]` inside an existing
`execution_oracle` to declare the SQLite base relation names in the simulated
candidate context. Names are unqualified and ASCII case-insensitive. Missing
evidence is unmeasured; an explicit empty list permits only a relation-free
candidate. The same supplied evidence applies to the case's mutations and
fixtures. For application experiments, construct that list from the exact
catalog evidence actually shown to the generator, not from the full catalog
or from the candidate SQL.

`relation_grounding` reports candidates checked across all their instances:

- `all_result_matches` requires passing every declared comparator on every
  fixture, regardless of evidence. `measured_result_matches` is the same count
  on only the evidence-measured subset.
- A measured match is counted as `grounded_result_matches` only when every
  observed relation was shown; otherwise it is an
  `ungrounded_result_matches` candidate. A query may use only shown relations
  and still answer the question incorrectly.
- `unmeasured` includes missing evidence or unsupported relation scope. Use
  the candidate status and reason to explain coverage; compare raw and
  grounded matches on the same measured denominator.

SQLite reports relation reads for the exact candidate statement, without
including fixture setup, reference execution, or reused prepared statements.
Aliases and CTE names aren't base-table IDs. This covers ordinary tables in a
single main SQLite fixture; views, other database scopes and unresolved reads
are unmeasured. It measures database-reported dependencies, not all syntactic
references (for example an unused CTE), column or literal provenance, user
authorization, or PostgreSQL/Aurora lineage. This is deliberately narrower
than full GEX, and the score does not change the runner's original exit gate
or any runtime validation policy.
