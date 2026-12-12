"""Entry point tests for snapshot-bound direct role validation."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from sqlguard import (
    Catalog,
    CatalogError,
    Code,
    DirectJoinIntent,
    MeasureIntent,
    Policy,
    QueryIntent,
    RelationshipRole,
    SemanticCatalog,
    SemanticEntity,
    SemanticFilter,
    SemanticMeasure,
    Severity,
    SQLGuard,
)

PHYSICAL = Catalog.from_dict(
    {
        "claims": {
            "columns": {"id": "int", "tenant_id": "int", "owner_id": "int", "reviewer_id": "int"},
            "foreign_keys": [
                {
                    "columns": ["tenant_id", "owner_id"],
                    "ref_table": "people",
                    "ref_columns": ["tenant_id", "id"],
                },
                {
                    "columns": ["tenant_id", "reviewer_id"],
                    "ref_table": "people",
                    "ref_columns": ["tenant_id", "id"],
                },
            ],
        },
        "people": {
            "columns": {"id": "int", "tenant_id": "int", "kind": "text", "active": "bool"},
            "primary_key": ["tenant_id", "id"],
        },
    }
)


def _catalog(*, owner_kind: str = "claim-owner") -> SemanticCatalog:
    return SemanticCatalog(
        "claims-v1",
        (
            SemanticEntity("claim", "claims", ("id",)),
            SemanticEntity("person", "people", ("tenant_id", "id")),
        ),
        relationships=(
            RelationshipRole(
                "claim_owner",
                "claim",
                "person",
                ("tenant_id", "owner_id"),
                ("tenant_id", "id"),
                "many_to_one",
                allowed_direction="forward",
                target_on_filters=(SemanticFilter("kind", "eq", (owner_kind,)),),
            ),
            RelationshipRole(
                "claim_reviewer",
                "claim",
                "person",
                ("tenant_id", "reviewer_id"),
                ("tenant_id", "id"),
                "many_to_one",
                target_on_filters=(SemanticFilter("kind", "eq", ("reviewer",)),),
            ),
        ),
    )


CATALOG = _catalog()
OWNER = "SELECT c.id FROM claims c JOIN people p ON p.tenant_id = c.tenant_id AND p.id = c.owner_id AND p.kind = 'claim-owner'"
REVIEWER = OWNER.replace("owner_id", "reviewer_id").replace("'claim-owner'", "'reviewer'")


def _intent(
    role: str = "claim_owner", *, kind: str = "inner", direction: str = "forward",
    digest: str = CATALOG.digest,
) -> QueryIntent:
    return QueryIntent(direct_join=DirectJoinIntent(role, digest, kind, direction))


def _guard(
    *, catalog: SemanticCatalog | None = CATALOG, enforcement: str = "block", dialect: str = "postgres"
) -> SQLGuard:
    return SQLGuard(
        PHYSICAL,
        Policy(intent_enforcement=enforcement, default_limit=None, on_missing_stats="ignore"),
        dialect=dialect,
        semantic_catalog=catalog,
    )


def _finding(result, *, reason: str, code: Code):
    matches = [v for v in result.violations if v.code is code and v.extra.get("reason") == reason]
    assert len(matches) == 1, result.to_dict()
    assert result.stats.intent is not None and not result.stats.intent.matched
    return matches[0]


def test_same_tables_two_roles_distinguished_by_approved_key_and_predicate():
    guard = _guard()
    for sql, intent in ((OWNER, _intent()), (REVIEWER, _intent("claim_reviewer"))):
        result = guard.validate(sql, intent=intent)
        assert result.valid, result.to_dict()
        assert result.stats.intent is not None
        assert result.stats.intent.confirmed == ["direct_join"]
        assert result.stats.intent.matched

    result = guard.validate(REVIEWER, intent=_intent())
    assert not result.valid and result.sql is None
    _finding(result, reason="role_keys_mismatch", code=Code.RELATIONSHIP_ROLE_MISMATCH)


def test_catalog_values_affect_digest_and_are_private_by_default():
    changed = _catalog(owner_kind="new-owner")
    assert changed.version == CATALOG.version
    assert changed.digest != CATALOG.digest
    assert "claim-owner" not in json.dumps(CATALOG.to_dict(include_physical=True))
    assert "target_on_filters" not in json.dumps(CATALOG.to_dict())
    assert "claim-owner" in json.dumps(CATALOG.to_dict(include_physical=True, include_values=True))
    assert _intent().to_dict()["direct_join"]["catalog_digest"] == CATALOG.digest
    assert "direct_join" not in QueryIntent().to_dict()

    result = _guard(catalog=changed).validate(OWNER, intent=_intent())
    assert not result.valid
    _finding(result, reason="catalog_digest_mismatch", code=Code.RELATIONSHIP_ROLE_MISMATCH)


def test_role_rejects_undeclared_or_untyped_predicates_at_construction():
    role = CATALOG.relationships[0]
    with pytest.raises(CatalogError, match="require equality"):
        replace(role, target_on_filters=(SemanticFilter("kind", "neq", ("other",)),))
    role = replace(role, target_on_filters=(SemanticFilter("unknown", "eq", ("other",)),))
    with pytest.raises(CatalogError, match="missing columns"):
        _guard(catalog=replace(CATALOG, relationships=(role,)))


def test_named_bound_value_and_swapped_equalities_are_checked_structurally():
    sql = (
        "SELECT c.id FROM claims c LEFT OUTER JOIN people p "
        "ON (:owner_kind = p.kind AND (c.owner_id = p.id)) AND c.tenant_id = p.tenant_id "
        "WHERE c.id = 2"
    )
    intent = _intent(kind="left")
    assert _guard().validate(sql, {"owner_kind": "claim-owner"}, intent=intent).valid
    wrong = _guard().validate(sql, {"owner_kind": "private-wrong-value"}, intent=intent)
    _finding(wrong, reason="role_predicate_mismatch", code=Code.RELATIONSHIP_ROLE_MISMATCH)
    privacy_safe = [v.to_dict() for v in wrong.violations if v.code is Code.RELATIONSHIP_ROLE_MISMATCH]
    assert "private-wrong-value" not in json.dumps(privacy_safe)
    assert "claim-owner" not in json.dumps(privacy_safe)


def test_left_join_cannot_move_role_predicate_to_where_or_filter_nullable_side():
    left = OWNER.replace("JOIN", "LEFT JOIN", 1)
    moved = left.replace("AND p.kind", "WHERE p.kind")
    extra_where = left + " WHERE p.active = TRUE"
    intent = _intent(kind="left")
    assert _guard().validate(left, intent=intent).valid
    _finding(_guard().validate(moved, intent=intent), reason="nullable_side_filter", code=Code.INTENT_UNDECIDABLE)
    _finding(_guard().validate(extra_where, intent=intent), reason="nullable_side_filter", code=Code.INTENT_UNDECIDABLE)
    _finding(_guard().validate(left, intent=_intent()), reason="join_type_mismatch", code=Code.RELATIONSHIP_ROLE_MISMATCH)


def test_reverse_direction_must_be_selected_and_allowed_by_the_role():
    sql = (
        "SELECT c.id FROM people p LEFT JOIN claims c "
        "ON p.tenant_id = c.tenant_id AND p.id = c.reviewer_id AND p.kind = 'reviewer'"
    )
    assert _guard().validate(
        sql, intent=_intent("claim_reviewer", kind="left", direction="reverse")
    ).valid
    _finding(
        _guard().validate(sql, intent=_intent("claim_reviewer", kind="left")),
        reason="role_endpoint_mismatch",
        code=Code.RELATIONSHIP_ROLE_MISMATCH,
    )
    _finding(
        _guard().validate(sql, intent=_intent(kind="left", direction="reverse")),
        reason="direction_not_allowed",
        code=Code.RELATIONSHIP_ROLE_MISMATCH,
    )


@pytest.mark.parametrize(
    ("sql", "reason", "code"),
    [
        (OWNER.replace("p.tenant_id = c.tenant_id AND ", ""), "role_keys_missing", Code.RELATIONSHIP_ROLE_MISMATCH),
        (OWNER.replace(" AND p.kind = 'claim-owner'", ""), "role_predicate_missing", Code.RELATIONSHIP_ROLE_MISMATCH),
        (OWNER + " AND p.id = c.reviewer_id", "role_keys_mismatch", Code.RELATIONSHIP_ROLE_MISMATCH),
        (OWNER + " OR c.id = 2", "unsupported_on_predicate", Code.INTENT_UNDECIDABLE),
        (OWNER + " AND p.active = TRUE", "unapproved_on_predicate", Code.INTENT_UNDECIDABLE),
        (OWNER.replace("people p", "(SELECT id, tenant_id, kind FROM people) p"), "unsupported_query_shape", Code.INTENT_UNDECIDABLE),
        (OWNER + " JOIN people p2 ON p2.id = c.owner_id", "unsupported_query_shape", Code.INTENT_UNDECIDABLE),
    ],
)
def test_mutations_are_blocked_or_explicitly_undecidable(sql, reason, code):
    result = _guard().validate(sql, intent=_intent())
    assert not result.valid and result.sql is None
    _finding(result, reason=reason, code=code)


def test_unavailable_catalog_dialect_and_unknown_role_do_not_silently_pass():
    cases = (
        (_guard(catalog=None), _intent(), "catalog_unavailable", Code.INTENT_UNDECIDABLE),
        (_guard(dialect="athena"), _intent(), "unsupported_query_shape", Code.INTENT_UNDECIDABLE),
        (_guard(), _intent("not-declared"), "unknown_role", Code.RELATIONSHIP_ROLE_MISMATCH),
    )
    for guard, intent, reason, code in cases:
        result = guard.validate(OWNER, intent=intent)
        assert not result.valid and result.sql is None
        _finding(result, reason=reason, code=code)


def test_existing_no_role_off_and_warn_modes_remain_compatible():
    assert _guard().validate(OWNER, intent=QueryIntent()).valid
    off = _guard(enforcement="off").validate(REVIEWER, intent=_intent())
    assert off.valid and off.stats.intent is None
    warn = _guard(enforcement="warn").validate(REVIEWER, intent=_intent())
    assert warn.valid
    assert _finding(warn, reason="role_keys_mismatch", code=Code.RELATIONSHIP_ROLE_MISMATCH).severity is Severity.WARNING



def test_confirmed_reverse_route_does_not_disable_measure_fanout():
    semantic = replace(
        CATALOG, measures=(SemanticMeasure("count_people", "person", "count", "id"),)
    )
    sql = (
        "SELECT COUNT(p.id) FROM people p JOIN claims c "
        "ON p.tenant_id = c.tenant_id AND p.id = c.reviewer_id AND p.kind = 'reviewer'"
    )
    direct = DirectJoinIntent("claim_reviewer", semantic.digest, direction="reverse")
    intent = QueryIntent(
        measures=(MeasureIntent("count", "id", "people", semantic_id="count_people"),),
        direct_join=direct,
    )
    result = _guard(catalog=semantic).validate(sql, intent=intent)
    assert not result.valid and result.sql is None
    assert result.stats.intent is not None and "direct_join" in result.stats.intent.confirmed
    assert any(
        item.code is Code.FANOUT_AGGREGATION_RISK
        and item.extra["relationship_role"] == "claim_reviewer"
        for item in result.violations
    )
