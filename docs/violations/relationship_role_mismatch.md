# `relationship_role_mismatch`

SQL joins a governed measure to another semantic entity without a declared
relationship role in the bound snapshot. Add a reviewed, foreign-key-backed
role to governance or choose a declared route; model-authored join predicates
cannot create trusted roles.

An explicit `DirectJoinIntent` also reports this finding when its snapshot
digest is stale, its role is unknown, or its supported SQL shape conflicts
with the selected endpoint, direction, join type, join keys, or catalog-owned
`ON` predicate. Review the privacy-safe reason, resolve the role from the
current catalog independently of the generated SQL, and regenerate from its
declared contract. Do not edit the role to make the query pass.
