# Governed semantic catalog

The optional `SemanticCatalog` binds stable business IDs to the physical
catalog SQLGuard already trusts. It lets an application say that an intent
requests `order_revenue`, while the guard—not the model—owns the definition
`SUM(orders.amount)`, its source grain, required predicates, and allowed
relationships.

## Trust boundary

Create the catalog from reviewed application configuration or imported
governance artifacts. Never accept a semantic catalog, physical mapping, or
relationship role from an end-user prompt or from the SQL-producing model.

`SemanticCatalog.to_dict()` returns a public view without physical table names,
column names, join columns, or metric-filter values. The complete local mapping
is available only through explicit `include_physical=True`; filter values need
the additional `include_values=True`. Applications making a schema-hiding
claim must still audit their complete model payload, including examples and
other prompt sections.

## Define and bind semantics

```python
from sqlguard import (
    MeasureIntent,
    Policy,
    QueryIntent,
    RelationshipRole,
    SQLGuard,
    SemanticCatalog,
    SemanticEntity,
    SemanticEvidence,
    SemanticFilter,
    SemanticMeasure,
)

semantic_catalog = SemanticCatalog(
    version="finance-2026-10",
    entities=[
        SemanticEntity("purchase", table="orders", grain=["id"]),
        SemanticEntity("item", table="line_items", grain=["id"]),
    ],
    measures=[
        SemanticMeasure(
            "order_revenue",
            entity="purchase",
            aggregation="sum",
            column="amount",
            source_grain=["id"],
            mandatory_filters=[SemanticFilter("status", "eq", ["paid"])],
        ),
    ],
    relationships=[
        RelationshipRole(
            "purchase_items",
            from_entity="purchase",
            to_entity="item",
            from_columns=["id"],
            to_columns=["order_id"],
            cardinality="one_to_many",
        ),
    ],
    evidence=[SemanticEvidence("governance://finance", version="7")],
)

guard = SQLGuard(
    catalog,
    Policy(intent_enforcement="block"),
    semantic_catalog=semantic_catalog,
)

intent = QueryIntent(
    measures=[
        MeasureIntent(
            "sum",
            column="amount",
            table="orders",
            alias="revenue",
            semantic_id="order_revenue",
        )
    ]
)
result = guard.validate(generated_sql, intent=intent)
```

Construction binds every entity, dimension, measure, grain column, filter
column, and relationship to the physical `Catalog`. Unknown mappings and
relationships without a declared physical foreign key raise `CatalogError`
immediately, before any query is validated.

## Runtime behavior

Semantic checks use the existing `intent_enforcement` rollout mode:

- `off` (default) skips intent and semantic validation;
- `warn` records warning findings while allowing otherwise valid SQL;
- `block` makes semantic findings execution-blocking errors.

This first delivery slice checks:

- whether a `MeasureIntent.semantic_id` exists in the bound snapshot;
- whether its aggregate, column, table, and distinctness match governance;
- whether every metric-owned filter is present without exposing its value;
- whether directly joined semantic entities have a declared role; and
- whether a direct one-to-many or many-to-many traversal can duplicate a
  measure before aggregation.

The catalog has a canonical SHA-256 `digest`. Input ordering does not affect
it, but semantic definitions, physical mappings, governed filter values,
evidence, or version changes do. The digest is included in `QueryStats` and
semantic violation metadata so audits can identify the exact snapshot used.

## Select and validate one direct join role

A trusted resolver can select a declared business role independently of the
SQL generator. The caller owns that decision; do not choose a role or its
direction by inspecting the generated SQL. Pass the exact catalog snapshot's
digest. Changing a role's required predicate invalidates the old handle,
even if the catalog's human-readable version label has not changed.

```python
from sqlguard import DirectJoinIntent, QueryIntent

intent = QueryIntent(
    direct_join=DirectJoinIntent(
        "purchase_items", semantic_catalog.digest, join_type="left", direction="forward"
    )
)
result = guard.validate(
    "SELECT p.id FROM orders AS p LEFT JOIN line_items AS i ON p.id = i.order_id",
    intent=intent,
)
```

A `RelationshipRole` may specify `target_on_filters`, a sequence of reviewed
`SemanticFilter(column, "eq", (value,))` definitions attached to the role's
`to_entity`, not the table currently on the right. This definition is part of
the catalog digest. Only comparison to a string, integer, or boolean literal
or an exactly typed named binding is supported. `DirectJoinIntent` carries
only the role ID, digest, intended join type and direction; it cannot supply
columns, modify predicates, or replace row or column access policy.
These checks use existing `off` / `warn` / `block` policy modes. Without a
direct-join intent, the previous semantic checks are unchanged.

### Proof boundary

This slice checks one direct PostgreSQL `INNER` or `LEFT` join of distinct
concrete tables in the processed SQL. The complete top-level `ON` conjunction
must match the declared key pairs and any required role predicates. Reordered
terms and operand order are supported. Role predicates in `WHERE` do not
satisfy `ON`; predicates on the nullable side of a `LEFT` join in `WHERE`
are outside this slice. A known wrong or stale role is a
[`relationship_role_mismatch`](violations/relationship_role_mismatch.md).
Unproven shapes give [`intent_undecidable`](violations/intent_undecidable.md)
and cannot pass in block mode.

This is intentionally narrower than a general join verifier: self-joins,
multiple edges, CTEs/subqueries, unsupported dialects, and extra `ON`
constraints (including any policy rewrite into `ON` that is not the exact
declared contract) are not certified. The role check does not rewrite a join or
change row access policy. It confirms a selected path, not aggregation grain.
The direct fan-out check remains conservative, and pre-aggregation,
multi-branch join shapes, and arbitrary output-grain compatibility are not
certified.
