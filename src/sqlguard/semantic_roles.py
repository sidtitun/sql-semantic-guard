"""Small, conservative proof of one catalog-owned direct join."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Any

from sqlglot import exp

from sqlguard.intent import DirectJoinIntent
from sqlguard.violations import Code, Severity, Violation

if TYPE_CHECKING:
    from sqlguard.semantic_catalog import RelationshipRole, SemanticCatalogIndex

_ColumnKey = tuple[str, str]
_EqualityKey = frozenset[_ColumnKey]


def _unparen(node: exp.Expression) -> exp.Expression:
    while isinstance(node, exp.Paren):
        node = node.this
    return node


def _conjuncts(node: exp.Expression) -> Iterator[exp.Expression]:
    pending = [node]
    while pending:
        current = _unparen(pending.pop())
        if isinstance(current, exp.And):
            pending.extend((current.expression, current.this))
        else:
            yield current


def _column(node: exp.Expression) -> _ColumnKey | None:
    node = _unparen(node)
    if (
        not isinstance(node, exp.Column)
        or not isinstance(node.this, exp.Identifier)
        or not isinstance(node.args.get("table"), exp.Identifier)
        or node.db
        or node.catalog
    ):
        return None
    return node.table, node.name


def _value(node: exp.Expression, params: Mapping[str, Any]) -> object:
    node = _unparen(node)
    if isinstance(node, exp.Placeholder):
        return params.get(node.name)
    if isinstance(node, exp.Boolean):
        return node.this
    if isinstance(node, exp.Literal):
        return node.to_py()
    if isinstance(node, exp.Neg) and isinstance(node.this, exp.Literal) and node.this.is_int:
        return -int(node.this.this)
    return None


def _plain_table(node: exp.Expression) -> bool:
    return (
        isinstance(node, exp.Table)
        and isinstance(node.this, exp.Identifier)
        and all(not val or key in {"this", "db", "alias"} for key, val in node.args.items())
        and (
            node.args.get("alias") is None
            or not node.args["alias"].args.get("columns")
        )
    )


def check_direct_role(
    tree: exp.Expression,
    intent: DirectJoinIntent,
    semantic: SemanticCatalogIndex | None,
    params: Mapping[str, Any],
    enforcement: str,
) -> tuple[RelationshipRole | None, Violation | None]:
    """Prove only the final qualified PostgreSQL shape this slice supports."""
    severity = Severity.ERROR if enforcement == "block" else Severity.WARNING

    def finding(reason: str, *, undecidable: bool = False) -> Violation:
        return Violation(
            Code.INTENT_UNDECIDABLE if undecidable else Code.RELATIONSHIP_ROLE_MISMATCH,
            severity,
            "Cannot prove the selected direct join role"
            if undecidable
            else "SQL or intent conflicts with the selected direct join role",
            hint=(
                "Use one explicit direct PostgreSQL INNER or LEFT JOIN with the approved ON contract."
                if undecidable
                else "Resolve the role against the current catalog and use only its approved join contract."
            ),
            extra={"intent_constraint": "direct_join", "reason": reason, "role_id": intent.role_id},
        )

    if semantic is None:
        return None, finding("catalog_unavailable", undecidable=True)
    if intent.catalog_digest != semantic.catalog.digest:
        return None, finding("catalog_digest_mismatch")
    role = semantic.relationships.get(intent.role_id)
    if role is None:
        return None, finding("unknown_role")
    if intent.direction == "reverse" and role.allowed_direction != "both":
        return None, finding("direction_not_allowed")
    if semantic.physical.dialect != "postgres" or not isinstance(tree, exp.Select):
        return None, finding("unsupported_query_shape", undecidable=True)

    from_ = tree.args.get("from_")
    joins = tree.args.get("joins") or []
    if (
        not isinstance(from_, exp.From)
        or len(joins) != 1
        or not isinstance(joins[0], exp.Join)
        or any(query is not tree for query in tree.find_all(exp.Query))
        or any(
            item.args.get("quoted") and item.name != semantic.physical.normalize(item.name)
            for item in tree.find_all(exp.Identifier)
        )
    ):
        return None, finding("unsupported_query_shape", undecidable=True)

    join = joins[0]
    left, right = from_.this, join.this
    if not (
        isinstance(left, exp.Table)
        and isinstance(right, exp.Table)
        and _plain_table(left)
        and _plain_table(right)
    ) or join.args.get("method") or join.args.get("using") or join.args.get("pivots"):
        return None, finding("unsupported_join_source", undecidable=True)

    side = join.side.upper()
    kind = join.kind.upper()
    on = join.args.get("on")
    if side == "LEFT" and kind in {"", "OUTER"}:
        actual_join_type = "left"
    elif not side and kind in {"", "INNER"}:
        actual_join_type = "inner"
    else:
        return None, finding("unsupported_join_type", undecidable=True)
    if actual_join_type != intent.join_type:
        return None, finding("join_type_mismatch")
    if not isinstance(on, exp.Expression):
        return None, finding("join_on_missing")

    source_alias, target_alias = left.alias_or_name, right.alias_or_name
    source_table, target_table = left, right
    if intent.direction == "reverse":
        source_alias, target_alias = target_alias, source_alias
        source_table, target_table = target_table, source_table

    def resolves(table: exp.Table, entity_id: str) -> bool:
        resolved, _ = semantic.physical.resolve(table.name, table.db)
        return resolved is semantic.entities[entity_id].table

    if (
        source_alias == target_alias
        or semantic.entities[role.from_entity].table is semantic.entities[role.to_entity].table
    ):
        return None, finding("ambiguous_join_sources", undecidable=True)
    if not resolves(source_table, role.from_entity) or not resolves(target_table, role.to_entity):
        return None, finding("role_endpoint_mismatch")

    where = tree.args.get("where")
    if actual_join_type == "left" and where is not None and any(
        column.table != left.alias_or_name for column in where.find_all(exp.Column)
    ):
        return None, finding("nullable_side_filter", undecidable=True)

    normalize = semantic.physical.normalize
    pending_keys: set[_EqualityKey] = {
        frozenset(((source_alias, normalize(from_col)), (target_alias, normalize(to_col))))
        for from_col, to_col in zip(role.from_columns, role.to_columns)
    }
    pending_values = {
        (target_alias, normalize(item.column)): item.values[0] for item in role.target_on_filters
    }
    for conjunct in _conjuncts(on):
        if not isinstance(conjunct, exp.EQ):
            return None, finding("unsupported_on_predicate", undecidable=True)
        left_key, right_key = _column(conjunct.this), _column(conjunct.expression)
        if left_key is not None and right_key is not None:
            key = frozenset((left_key, right_key))
            if key not in pending_keys:
                return None, finding("role_keys_mismatch")
            pending_keys.remove(key)
            continue
        if left_key is not None:
            key_col, value = left_key, _value(conjunct.expression, params)
        elif right_key is not None:
            key_col, value = right_key, _value(conjunct.this, params)
        else:
            return None, finding("unsupported_on_predicate", undecidable=True)
        if key_col not in pending_values:
            return None, finding("unapproved_on_predicate", undecidable=True)
        expected = pending_values.pop(key_col)
        if type(value) is not type(expected) or value != expected:
            return None, finding("role_predicate_mismatch")

    if pending_keys:
        return None, finding("role_keys_missing")
    if pending_values:
        return None, finding("role_predicate_missing")
    return role, None
