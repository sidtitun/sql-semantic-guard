"""SQLGuard: the validation pipeline that ties every check together.

Pipeline (each stage appends structured violations; ERROR blocks execution)::

    parse -> statement gate -> function gate -> name binding -> qualification
          -> type checks -> column policy -> row-level security -> limits
          -> join sanity -> partition filters -> cost estimation -> render

The guard is stateless per call and thread-safe: build one per (catalog,
policy, dialect) and share it.
"""

from __future__ import annotations

import hashlib
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from sqlglot import exp
from sqlglot.dialects.dialect import Dialect

from sqlguard import analyzer, cost, rewrite, rls, semantics
from sqlguard.audit import AuditRecord
from sqlguard.catalog import Catalog, CatalogIndex, match_table
from sqlguard.errors import PolicyError, ValidationFailed
from sqlguard.intent import QueryIntent, check_query_intent
from sqlguard.parameters import ParameterError, render_parameters
from sqlguard.policy import ColumnRule, Policy, PolicySet
from sqlguard.scopeindex import ScopeIndex
from sqlguard.semantic_catalog import (
    SemanticCatalog,
    SemanticCatalogIndex,
    check_semantic_catalog,
)
from sqlguard.semantic_roles import check_direct_role
from sqlguard.violations import (
    Code,
    QueryStats,
    Rewrite,
    RewriteKind,
    Severity,
    ValidationResult,
    Violation,
)

logger = logging.getLogger("sqlguard")

_DIALECT_ALIASES = {
    "postgresql": "postgres",
    "psql": "postgres",
    "pg": "postgres",
    "awsathena": "athena",
}

# Violations that leave nothing sane to execute; they block even under
# Policy(enforcement="log_only") shadow mode.
_HARD_STOP_CODES = frozenset(
    {
        Code.PARAMETER_ERROR,
        Code.PARSE_ERROR,
        Code.MULTIPLE_STATEMENTS,
        Code.DISALLOWED_STATEMENT,
        Code.DISALLOWED_COMMAND,
        Code.NESTED_WRITE,
        Code.SELECT_INTO,
        Code.LOCKING_CLAUSE,
        Code.INTERNAL_ERROR,
    }
)


class SQLGuard:
    """Validate, constrain, and rewrite LLM-generated SQL before execution.

    Args:
        catalog: the tables the query is allowed to touch (ground truth).
        policy: what to enforce; defaults to a sane read-only policy.
        dialect: ``"postgres"`` or ``"athena"`` (any sqlglot dialect parses,
            but these two are what the test suite pins down).
        estimators: cost estimators to run, in order. Defaults to the
            catalog-statistics heuristic. Estimators after the first only run
            when the query has no blocking errors (so e.g. EXPLAIN-based
            estimators never see invalid SQL).
        semantic_catalog: optional governed business semantics, eagerly bound
            to ``catalog``. Semantic checks run only when an intent is supplied
            and ``intent_enforcement`` is ``warn`` or ``block``.
    """

    def __init__(
        self,
        catalog: Catalog,
        policy: Policy | PolicySet | None = None,
        dialect: str = "postgres",
        estimators: Sequence[cost.CostEstimator] | None = None,
        semantic_catalog: SemanticCatalog | None = None,
    ) -> None:
        raw = (dialect or "postgres").lower().strip()
        self.dialect = _DIALECT_ALIASES.get(raw, raw)
        try:
            Dialect.get_or_raise(self.dialect)
        except Exception as e:
            raise PolicyError(f"Unknown SQL dialect {dialect!r}: {e}") from e
        self.catalog = catalog
        self.policy_set: PolicySet | None = policy if isinstance(policy, PolicySet) else None
        if self.policy_set is not None:
            self.policy: Policy = self.policy_set.base
        elif policy is None:
            self.policy = Policy()
        else:
            assert isinstance(policy, Policy)
            self.policy = policy
        self._audit_observers: list[Callable[[AuditRecord], None]] = []
        self.index = CatalogIndex(catalog, self.dialect)
        self.semantic_catalog = semantic_catalog
        self.semantic_index = (
            SemanticCatalogIndex(semantic_catalog, self.index)
            if semantic_catalog is not None
            else None
        )
        self.estimators: list[cost.CostEstimator] = (
            list(estimators) if estimators is not None else [cost.HeuristicCostEstimator()]
        )
        self._validate_rls_config(self.policy)
        if self.policy_set is not None:
            for role in self.policy_set.roles:
                self._validate_rls_config(self.policy_set.resolve(role))

    # ------------------------------------------------------------------ #

    def _validate_rls_config(self, policy: Policy) -> None:
        """Surface RLS misconfiguration at construction, not per query."""
        for rule in policy.rls:
            if rule.is_expression and policy.rls_strategy == "require":
                raise PolicyError(
                    "rls_strategy='require' currently supports only column-based RLS rules"
                )
            if rule.is_expression:
                template = rule.predicate_template(self.dialect)
                function_errors = analyzer.function_gate(
                    template,
                    policy.effective_function_denylist(self.dialect),
                    policy.function_allowlist,
                    self.dialect,
                )
                function_errors.extend(
                    analyzer.check_function_signatures(
                        template,
                        self.dialect,
                        policy.effective_function_denylist(self.dialect),
                        policy.function_allowlist,
                    )
                )
                if function_errors:
                    raise PolicyError(
                        "invalid function in RLS predicate: " + function_errors[0].message
                    )
            matched = [
                t
                for t in self.catalog.tables
                if match_table(rule.table, t, self.index, rule.schema)
            ]
            if not rule.is_pattern and not matched:
                raise PolicyError(
                    f"RLS rule targets table {rule.table!r} which is not in the catalog"
                )
            required_columns = (
                rule.predicate_columns(self.dialect)
                if rule.is_expression
                else frozenset({rule.column or ""})
            )
            if rule.on_missing_column == "error":
                missing = [
                    f"{table.display_name}.{column}"
                    for table in matched
                    for column in required_columns
                    if table.column(column) is None
                ]
                if missing:
                    raise PolicyError(
                        "RLS rule column(s) missing on matched table(s): "
                        + ", ".join(sorted(missing)[:5])
                        + "; fix the rule or set on_missing_column='skip'"
                    )

    # ------------------------------------------------------------------ #

    def validate(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        role: str | None = None,
        intent: QueryIntent | None = None,
    ) -> ValidationResult:
        """Validate one statement. Never raises for problems *in the SQL*."""
        # Snapshot observers at entry; configure instrumentation at startup.
        observers = tuple(self._audit_observers)
        policy = self.policy
        auditing = policy.audit_sink is not None or bool(observers)
        started = time.perf_counter() if auditing else 0.0
        at = datetime.now(timezone.utc) if auditing else None
        result: ValidationResult | None = None
        error_type: str | None = None
        try:
            try:
                policy = self._policy_for_role(role)
            except PolicyError:
                error_type = "PolicyError"
                raise
            try:
                result = self._validate(sql, dict(params or {}), policy, role, intent)
            except Exception as e:  # safety net: never expose exception contents
                error_type = type(e).__name__
                logger.error("sqlguard internal error while validating (%s)", error_type)
                result = ValidationResult(
                    valid=False,
                    sql=None,
                    original_sql=sql,
                    dialect=self.dialect,
                    stats=QueryStats(role=role),
                    violations=[
                        Violation(
                            Code.INTERNAL_ERROR,
                            Severity.ERROR,
                            f"Validator error ({error_type}); failing closed",
                            hint="Simplify the query or report this as a sqlguard bug.",
                        )
                    ],
                )
            return result
        finally:
            if at is not None:
                # Audit construction/delivery must never replace a verdict or
                # a configuration exception. Do not log sink exception text:
                # it may contain SQL or parameter values.
                try:
                    record = AuditRecord(
                        at=at,
                        dialect=self.dialect,
                        role=role,
                        sql_sha256=hashlib.sha256(
                            sql.encode("utf-8", errors="surrogatepass")
                        ).hexdigest(),
                        param_keys=tuple(sorted(params.keys())) if params is not None else (),
                        valid=result.valid if result is not None else False,
                        would_block=result.would_block if result is not None else False,
                        violation_codes=tuple(
                            dict.fromkeys(v.code.value for v in result.violations)
                        )
                        if result is not None
                        else (),
                        rewrite_kinds=tuple(dict.fromkeys(r.kind.value for r in result.rewrites))
                        if result is not None
                        else (),
                        tables=tuple(result.stats.tables) if result is not None else (),
                        estimated_bytes=result.stats.cost.bytes_scanned
                        if result is not None and result.stats.cost
                        else None,
                        duration_ms=(time.perf_counter() - started) * 1000,
                        error_type=error_type,
                        sql=sql if policy.audit_include_sql else None,
                    )
                    sinks = (
                        (policy.audit_sink,) if policy.audit_sink is not None else ()
                    ) + observers
                    for sink in sinks:
                        try:
                            sink(record)
                        except Exception:
                            logger.warning("sqlguard audit sink failed; record delivery lost")
                except Exception:
                    logger.warning("sqlguard audit record could not be constructed")

    def validate_or_raise(
        self,
        sql: str,
        params: Mapping[str, Any] | None = None,
        *,
        role: str | None = None,
        intent: QueryIntent | None = None,
    ) -> ValidationResult:
        """Like :meth:`validate`, raising :class:`ValidationFailed` on errors."""
        result = self.validate(sql, params, role=role, intent=intent)
        if not result.valid:
            raise ValidationFailed(result)
        return result

    # ------------------------------------------------------------------ #

    def _policy_for_role(self, role: str | None) -> Policy:
        if self.policy_set is None:
            if role is not None:
                raise PolicyError("role was supplied but this guard has no PolicySet")
            return self.policy
        return self.policy_set.resolve(role)

    def _validate(
        self,
        sql: str,
        params: dict[str, Any],
        policy: Policy,
        role: str | None,
        intent: QueryIntent | None,
    ) -> ValidationResult:
        dialect, index = self.dialect, self.index
        violations: list[Violation] = []
        rewrites: list[Rewrite] = []
        stats = QueryStats(
            role=role,
            semantic_catalog_digest=(
                self.semantic_catalog.digest if self.semantic_catalog is not None else None
            ),
        )
        run, skipped = stats.checks_run, stats.checks_skipped
        audited_sql: str | None = None
        bound_parameters: dict[str, Any] | list[Any] | None = None
        all_checks = [
            "statement_gate",
            "complexity_checks",
            "function_policy",
            "function_signature_checks",
            "name_binding",
            "qualification",
            "type_checks",
            "function_type_checks",
            "aggregation_checks",
            "domain_checks",
            "column_policy",
            "row_level_security",
            "limit_enforcement",
            "join_checks",
            "partition_filters",
            "intent_checks",
            "semantic_catalog",
            "cost_estimation",
            "output_audit",
        ]

        def finalize(tree: exp.Expression | None) -> ValidationResult:
            has_errors = any(v.is_error for v in violations)
            valid = not has_errors
            would_block = False
            if (
                has_errors
                and policy.enforcement == "log_only"
                and tree is not None
                and not any(v.code in _HARD_STOP_CODES for v in violations if v.is_error)
            ):
                # Shadow mode: record everything, block nothing blockable-only.
                # Rewrites (RLS, limits, column drops) were still applied — the
                # query runs protected; would_block carries the truth for
                # measurement. Hard-stop classes never reach here (tree is
                # None or their codes match).
                valid = True
                would_block = True
            out_sql = audited_sql if valid and tree is not None else None
            skipped.extend(c for c in all_checks if c not in run and c not in skipped)
            return ValidationResult(
                valid=valid,
                sql=out_sql,
                original_sql=sql,
                dialect=dialect,
                violations=violations,
                rewrites=rewrites,
                stats=stats,
                would_block=would_block,
                parameters=bound_parameters if out_sql is not None else None,
            )

        # 1. parse ---------------------------------------------------------
        run.append("parse")
        root, parse_violations = analyzer.parse_statement(sql, dialect)
        violations.extend(parse_violations)
        if root is None:
            if policy.check_function_signatures:
                run.append("function_signature_checks")
                violations.extend(
                    analyzer.diagnose_function_signatures(
                        sql,
                        dialect,
                        policy.effective_function_denylist(dialect),
                        policy.function_allowlist,
                    )
                )
            else:
                skipped.append("function_signature_checks")
            return finalize(None)
        stats.statement = type(root).__name__.lower()

        # 2. statement gate --------------------------------------------------
        run.append("statement_gate")
        gate = analyzer.statement_gate(root, dialect)
        violations.extend(gate)
        if gate:
            # Not a plain SELECT: nothing downstream is meaningful or safe.
            return finalize(None)

        # 2b. complexity gate -------------------------------------------------
        # Run before binding/qualification so configured ceilings reject query
        # bombs without paying for the expensive semantic pipeline. Shadow mode
        # deliberately continues to produce the protected, runnable SQL needed
        # to measure would-block rates.
        if policy.complexity_limits_enabled:
            run.append("complexity_checks")
            stats.complexity, complexity_violations = analyzer.check_complexity(root, policy)
            violations.extend(complexity_violations)
            if complexity_violations and policy.enforcement == "block":
                return finalize(root)
        else:
            skipped.append("complexity_checks")

        # 3. function policy -------------------------------------------------
        run.append("function_policy")
        violations.extend(
            analyzer.function_gate(
                root,
                policy.effective_function_denylist(dialect),
                policy.function_allowlist,
                dialect,
            )
        )
        if policy.check_function_signatures:
            run.append("function_signature_checks")
            violations.extend(
                analyzer.check_function_signatures(
                    root,
                    dialect,
                    policy.effective_function_denylist(dialect),
                    policy.function_allowlist,
                )
            )
        else:
            skipped.append("function_signature_checks")

        # 4. name binding -----------------------------------------------------
        run.append("name_binding")
        bind = semantics.bind_names(root, index)
        violations.extend(bind.violations)
        stats.tables = bind.tables
        binding_failed = any(v.is_error for v in bind.violations)

        # 5. qualification (star expansion, canonical names) -------------------
        tree: exp.Expression = root
        qualified = False
        if binding_failed:
            skipped.extend(["qualification", "type_checks"])
        else:
            run.append("qualification")
            had_star = semantics.mark_star_selects(tree) > 0
            tree, qualified, qv = semantics.qualify_tree(tree, index, policy, dialect)
            if qv is not None:
                violations.append(qv)
            if qualified and had_star and policy.expand_star:
                rewrites.append(
                    Rewrite(
                        RewriteKind.STAR_EXPANDED,
                        "Expanded SELECT * to explicit columns",
                    )
                )

        # 6. type checks --------------------------------------------------------
        annotated = None
        if qualified and (policy.check_types or policy.check_function_signatures):
            annotated = semantics.annotate_query_types(tree, index, dialect)
        if annotated is not None and policy.check_types:
            run.append("type_checks")
            violations.extend(semantics.check_comparison_types(annotated, dialect))
        else:
            skipped.append("type_checks")
        if annotated is not None and policy.check_function_signatures:
            run.append("function_type_checks")
            violations.extend(semantics.check_function_types(annotated, dialect, policy))
        else:
            skipped.append("function_type_checks")

        # Shared scope index: built once here, reused by every remaining stage.
        # Predicate/limit/projection mutations don't change source topology;
        # apply_rls invalidates it on the one mutation that does (subquery wraps).
        scope_index = ScopeIndex(tree, index)

        # 7. aggregation correctness --------------------------------------------
        if qualified and policy.check_aggregation:
            run.append("aggregation_checks")
            violations.extend(
                semantics.check_aggregation(tree, index, dialect, scope_index=scope_index)
            )
        else:
            skipped.append("aggregation_checks")

        run.append("domain_checks")
        violations.extend(
            semantics.check_allowed_values(tree, index, policy, dialect, scope_index=scope_index)
        )

        # 8. column policy --------------------------------------------------------
        run.append("column_policy")
        col_violations, col_rewrites = rewrite.apply_column_rules(
            tree, index, policy, dialect, scope_index=scope_index
        )
        violations.extend(col_violations)
        rewrites.extend(col_rewrites)

        # 8. row-level security ------------------------------------------------
        run.append("row_level_security")
        rls_violations, rls_rewrites = rls.apply_rls(
            tree, index, policy, params, dialect, scope_index=scope_index
        )
        violations.extend(rls_violations)
        rewrites.extend(rls_rewrites)
        if policy.paramstyle is not None and any(v.is_error for v in rls_violations):
            # Explicit driver mode requires complete, trusted tenant bindings,
            # even when measuring other policy violations in shadow mode.
            return finalize(None)

        # 9. limit enforcement ---------------------------------------------------
        run.append("limit_enforcement")
        new_tree, limit_rewrites = rewrite.enforce_limit(tree, policy)
        rewrites.extend(limit_rewrites)
        if new_tree is not tree:  # defensive: builders normally mutate in place
            tree = new_tree
            scope_index = ScopeIndex(tree, index)

        # 10. join sanity ---------------------------------------------------------
        if policy.check_joins:
            run.append("join_checks")
            violations.extend(
                cost.check_joins(tree, index, policy, dialect, scope_index=scope_index)
            )
        else:
            skipped.append("join_checks")

        # 11. partition filters ------------------------------------------------
        run.append("partition_filters")
        part_violations, part_flags = cost.check_partition_filters(
            tree, index, policy, dialect, scope_index=scope_index
        )
        violations.extend(part_violations)

        # 11b. independent intent contract ------------------------------------
        if intent is not None and policy.intent_enforcement != "off":
            run.append("intent_checks")
            stats.intent, intent_violations = check_query_intent(
                tree, intent, index, params, policy.intent_enforcement
            )
            violations.extend(intent_violations)
        else:
            skipped.append("intent_checks")

        proved_direct_role = None
        if intent is not None and intent.direct_join is not None and stats.intent is not None:
            proved_direct_role, role_finding = check_direct_role(
                tree, intent.direct_join, self.semantic_index, params, policy.intent_enforcement
            )
            if role_finding is None:
                stats.intent.confirmed.append("direct_join")
            elif role_finding.code is Code.INTENT_UNDECIDABLE:
                stats.intent.undecidable.append("direct_join")
            else:
                stats.intent.conflicting.append("direct_join")
            if role_finding is not None:
                violations.append(role_finding)

        if (
            intent is not None
            and self.semantic_index is not None
            and policy.intent_enforcement != "off"
        ):
            run.append("semantic_catalog")
            violations.extend(
                check_semantic_catalog(
                    tree,
                    intent,
                    self.semantic_index,
                    params,
                    policy.intent_enforcement,
                    proved_direct_role=proved_direct_role,
                )
            )
        else:
            skipped.append("semantic_catalog")

        # 12. final output audit -------------------------------------------------
        # Render once, then independently parse and gate the exact SQL that will
        # be returned and passed to external estimators such as EXPLAIN.
        run.append("output_audit")
        rendered = tree.sql(dialect=dialect, pretty=policy.pretty_sql)
        audit_root, audit_violations = analyzer.parse_statement(rendered, dialect)
        audit_gate = (
            analyzer.statement_gate(audit_root, dialect)
            if audit_root is not None and not audit_violations
            else []
        )
        if audit_root is None or audit_violations or audit_gate:
            violations.append(
                Violation(
                    Code.INTERNAL_ERROR,
                    Severity.ERROR,
                    "Rendered SQL failed the final read-only safety audit; failing closed",
                    hint="Regenerate the query or report this as a sqlguard bug.",
                )
            )
            return finalize(None)
        audited_sql = rendered
        if policy.paramstyle is not None:
            try:
                audited_sql, bound_parameters = render_parameters(
                    tree, dialect, policy.paramstyle, params, policy.pretty_sql
                )
            except ParameterError as exc:
                violations.append(Violation(Code.PARAMETER_ERROR, Severity.ERROR, str(exc)))
                return finalize(None)

        # 13. cost estimation ---------------------------------------------------
        run.append("cost_estimation")
        inputs = cost.EstimateInputs(
            tree=tree,
            index=index,
            policy=policy,
            dialect=dialect,
            partition_flags=part_flags,
            scope_index=scope_index,
        )
        for i, estimator in enumerate(self.estimators):
            if i > 0 and any(v.is_error for v in violations):
                break  # secondary estimators (e.g. EXPLAIN) need runnable SQL
            estimate, est_violations = estimator.estimate(rendered, inputs)
            violations.extend(est_violations)
            if estimate is not None:
                stats.cost = estimate

        # stats: referenced columns on the final tree -----------------------
        referenced = semantics.collect_referenced_columns(tree, index, scope_index=scope_index)
        for (schema, name), cols in sorted(referenced.items()):
            display = f"{schema}.{name}" if schema else name
            stats.referenced_columns[display] = (
                ["*"] if cols is semantics.ALL_COLUMNS else sorted(cols or ())
            )

        return finalize(tree)

    # ------------------------------------------------------------------ #

    def policy_prompt(self, max_tables: int = 50, *, role: str | None = None) -> str:
        """A schema+rules block to include in the SQL-generation prompt.

        Prevention beats repair: telling the model the real schema and the
        house rules up front cuts violation rates dramatically.
        """
        policy = self._policy_for_role(role)
        lines: list[str] = [f"You are writing {self.dialect} SQL. Available tables:"]
        for t in self.catalog.tables[:max_tables]:
            cols = ", ".join(f"{c.name} {c.type}" for c in t.columns)
            extras = ""
            if t.partition_columns:
                extras = f" [partitioned by {', '.join(t.partition_columns)}]"
            lines.append(f"- {t.display_name}({cols}){extras}")
        if len(self.catalog.tables) > max_tables:
            lines.append(f"- ... and {len(self.catalog.tables) - max_tables} more tables")

        lines.append("Rules:")
        lines.append("- Write exactly one read-only SELECT statement. No writes, DDL, or commands.")
        lines.append("- Only reference the tables and columns listed above.")
        if policy.rls:
            rls_descriptions: list[str] = []
            for rule in policy.rls:
                description = rule.predicate if rule.is_expression else rule.column
                assert description is not None
                rls_descriptions.append(description)
            lines.append(
                f"- Row-level security ({'; '.join(sorted(rls_descriptions))}) "
                "is applied automatically; "
                "do not add those filters yourself."
            )
        if policy.default_limit:
            lines.append(
                f"- Results are capped at {policy.default_limit} rows unless you "
                "specify a smaller LIMIT."
            )
        denied = [r for r in policy.column_rules if r.action == "deny"]
        if denied:
            descriptions: list[str] = []
            for r in denied:
                if r.tags:
                    descriptions.append("any column tagged " + "/".join(sorted(r.tags)))
                elif r.column != "*":
                    scope = "" if r.table == "*" else f" on {r.table}"
                    descriptions.append(f"{r.column}{scope}")
            if not descriptions:
                # Concrete restricted columns resolved from the catalog.
                concrete = self._resolve_denied_columns(denied)
                descriptions.extend(concrete)
            if descriptions:
                lines.append(
                    "- Never reference these restricted columns: "
                    + ", ".join(dict.fromkeys(descriptions))
                )
        masked = [r for r in policy.column_rules if r.action == "mask"]
        if masked:
            descriptions = []
            for r in masked:
                if r.tags:
                    descriptions.append("any column tagged " + "/".join(sorted(r.tags)))
                elif r.column != "*":
                    scope = "" if r.table == "*" else f" on {r.table}"
                    descriptions.append(f"{r.column}{scope}")
            if descriptions:
                lines.append(
                    "- These projected columns are masked automatically: "
                    + ", ".join(dict.fromkeys(descriptions))
                    + ". Do not use them in predicates unless the policy permits it."
                )
        parted = [t for t in self.catalog.tables if t.partition_columns]
        if parted and policy.effective_require_partition_filter(self.dialect):
            lines.append(
                "- Always filter partitioned tables on a partition column "
                "(otherwise the query is rejected)."
            )
        return "\n".join(lines)

    def _resolve_denied_columns(self, denied: Sequence[ColumnRule]) -> list[str]:
        """Concrete ``table.column`` names matched by wildcard/tag deny rules."""
        from sqlguard.catalog import match_table
        from sqlguard.rewrite import _rule_matches

        names: list[str] = []
        for t in self.catalog.tables:
            for c in t.columns:
                for r in denied:
                    if r.table != "*" and not match_table(r.table, t, self.index):
                        continue
                    if _rule_matches(r, self.index, t, c.name, c.tags):
                        names.append(f"{t.name}.{c.name}")
                        break
        return names

    # ------------------------------------------------------------------ #

    @classmethod
    def from_database(
        cls,
        db_url: str,
        schemas: Sequence[str] | None = None,
        dialect: str | None = None,
        policy: Policy | PolicySet | None = None,
        include_stats: bool = True,
        estimators: Sequence[cost.CostEstimator] | None = None,
        semantic_catalog: SemanticCatalog | None = None,
        **policy_kwargs: Any,
    ) -> SQLGuard:
        """Reflect a live database into a catalog and build a guard.

        Requires the ``sqlalchemy`` extra: ``pip install sql-semantic-guard[postgres]``.
        Extra keyword arguments are passed through to :class:`Policy`.
        """
        try:
            from sqlalchemy import create_engine
        except ImportError as e:  # pragma: no cover
            raise ImportError(
                "SQLGuard.from_database requires SQLAlchemy: "
                "pip install 'sql-semantic-guard[postgres]'"
            ) from e
        from sqlguard.reflect import catalog_from_sqlalchemy

        engine = create_engine(db_url)
        catalog = catalog_from_sqlalchemy(engine, schemas=schemas, include_stats=include_stats)
        if dialect is None:
            dialect = engine.dialect.name
        if policy is None and policy_kwargs:
            policy = Policy(**policy_kwargs)
        return cls(
            catalog=catalog,
            policy=policy,
            dialect=dialect,
            estimators=estimators,
            semantic_catalog=semantic_catalog,
        )
