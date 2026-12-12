# `intent_undecidable`

SQL Semantic Guard cannot deterministically compare the outer query shape with
the supplied `QueryIntent`. In `block` mode the query fails closed; in `warn`
mode it is allowed with a warning.

Rewrite the result as one outer `SELECT`, or run in warning mode while the
application adjudicates unsupported shapes.

A direct-join intent is only certified for the [documented small PostgreSQL
shape](../SEMANTIC_CATALOG.md#proof-boundary). Unsupported joins, missing
catalog evidence, or extra `ON` constraints are not confirmed. Rewrite to the
approved direct shape or route to a caller that can adjudicate the query.
