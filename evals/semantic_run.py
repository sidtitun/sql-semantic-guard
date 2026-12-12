"""Run the semantic intent and multi-instance evaluation smoke corpus."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

from evals.semantic_corpus import (
    build_semantic_guard,
    intent_from_dict,
    load_semantic_corpus,
    sqlite_relation_id,
)


def compare_rows(
    expected: Sequence[tuple[Any, ...]],
    actual: Sequence[tuple[Any, ...]],
    comparator: str,
) -> bool:
    """Compare query results without collapsing bag semantics accidentally."""
    if comparator == "ordered":
        return list(expected) == list(actual)
    if comparator == "set":
        return set(expected) == set(actual)
    if comparator == "multiset":
        return Counter(expected) == Counter(actual)
    raise ValueError(f"unknown result comparator: {comparator}")


def _execute(
    setup_sql: Sequence[str],
    sql: str,
    params: Mapping[str, Any],
    *,
    observe_relations: bool = False,
) -> tuple[list[tuple[Any, ...]], frozenset[str] | None]:
    """Return fixture rows and, when supported, base relations resolved by SQLite."""
    connection = sqlite3.connect(":memory:", cached_statements=0)
    try:
        for statement in setup_sql:
            connection.execute(statement)
        reads: set[str] = set()
        supported = False
        if observe_relations:
            databases = {row[1] for row in connection.execute("PRAGMA database_list")}
            # SQLite may omit the database in SQLITE_READ when no column was
            # read (e.g. COUNT(*)). Only infer main in a single-schema fixture.
            supported = databases == {"main"}
            tables = {
                sqlite_relation_id(row[0])
                for row in connection.execute(
                    "SELECT name FROM main.sqlite_master "
                    "WHERE type = 'table' AND upper(sql) NOT LIKE 'CREATE VIRTUAL TABLE%'"
                )
            }

            def observe(
                action: int,
                table: str | None,
                _column: str | None,
                database: str | None,
                _source: str | None,
            ) -> int:
                nonlocal supported
                if action == sqlite3.SQLITE_READ:
                    name = sqlite_relation_id(table) if table is not None else None
                    if name is None or name not in tables or database not in (None, "main"):
                        supported = False
                    else:
                        reads.add(name)
                return sqlite3.SQLITE_OK

            connection.set_authorizer(observe)
        rows = [tuple(row) for row in connection.execute(sql, dict(params)).fetchall()]
        return rows, frozenset(reads) if supported else None
    finally:
        connection.close()


def _record_relation_grounding(
    summary: dict[str, Any],
    candidate_id: str,
    shown: Sequence[str] | None,
    comparisons: Sequence[Mapping[str, bool]],
    observations: Sequence[frozenset[str] | None],
) -> None:
    # Use every declared comparator on every fixture, not a single matching
    # instance or a weaker set-only match.
    matched = all(all(instance.values()) for instance in comparisons)
    summary["all_result_matches"] += int(matched)
    detail: dict[str, Any] = {"candidate_id": candidate_id, "result_match": matched}
    if shown is None or any(observed is None for observed in observations):
        detail["status"] = "unmeasured"
        detail["reason"] = "no_relation_evidence" if shown is None else "unsupported_fixture_scope"
        summary["unmeasured"] += 1
    else:
        expected_relations = {sqlite_relation_id(name) for name in shown}
        unshown = {
            name
            for observed in observations
            if observed is not None
            for name in observed
            if name not in expected_relations
        }
        detail["status"] = "ungrounded" if unshown else "grounded"
        detail["unshown_relations"] = sorted(unshown)
        summary["measured"] += 1
        summary["measured_result_matches"] += int(matched)
        if matched:
            key = "ungrounded_result_matches" if unshown else "grounded_result_matches"
            summary[key] += 1
    summary["candidates"].append(detail)


def evaluate_semantic() -> dict[str, Any]:
    """Evaluate deterministic intent mutations and counterfactual instances."""
    corpus = load_semantic_corpus()
    guard = build_semantic_guard()
    report: dict[str, Any] = {
        "schema_version": corpus.schema_version,
        "corpus_id": corpus.corpus_id,
        "oracle": corpus.oracle,
        "case_count": len(corpus.cases),
        "adjudication": Counter(),
        "answerability": Counter(),
        "accepted_sql_total": 0,
        "accepted_sql_passed": 0,
        "deterministic_mutations_total": 0,
        "deterministic_mutations_detected": 0,
        "known_gaps_total": 0,
        "known_gaps_observed": 0,
        "mutation_classes": {},
        "required_ambiguities": 0,
        "execution_pairs": 0,
        "set_only_matches": 0,
        "data_only_coincidences": 0,
        "relation_grounding": {
            "measured": 0,
            "unmeasured": 0,
            "all_result_matches": 0,
            "measured_result_matches": 0,
            "grounded_result_matches": 0,
            "ungrounded_result_matches": 0,
            "candidates": [],
        },
        "failures": [],
    }

    for case in corpus.cases:
        report["adjudication"][case["adjudication"]["status"]] += 1
        report["answerability"][case["answerability"]] += 1
        report["required_ambiguities"] += sum(
            1 for issue in case.get("ambiguities", []) if issue.get("required")
        )
        if case["adjudication"]["status"] != "accepted" or case["answerability"] != "answerable":
            continue

        intent = intent_from_dict(case["intent"])
        params = case.get("params", {})
        for sql in case["accepted_sql"]:
            report["accepted_sql_total"] += 1
            result = guard.validate(sql, params, intent=intent)
            if result.valid and result.stats.intent is not None and result.stats.intent.matched:
                report["accepted_sql_passed"] += 1
            else:
                report["failures"].append(
                    f"{case['case_id']}: accepted SQL did not match intent"
                )

        for mutation in case.get("mutations", []):
            result = guard.validate(
                mutation["sql"], mutation.get("params", params), intent=intent
            )
            mutation_class = mutation["class"]
            class_report = report["mutation_classes"].setdefault(
                mutation_class, {"total": 0, "detected": 0, "known_gap": 0}
            )
            class_report["total"] += 1
            codes = {violation.code.value for violation in result.violations}
            if mutation["expected_guard"] == "blocked":
                report["deterministic_mutations_total"] += 1
                expected_codes = set(mutation.get("expected_codes", []))
                detected = not result.valid and expected_codes <= codes
                if detected:
                    report["deterministic_mutations_detected"] += 1
                    class_report["detected"] += 1
                else:
                    report["failures"].append(
                        f"{case['case_id']}/{mutation['mutation_id']}: mutation was not blocked as expected"
                    )
            else:
                report["known_gaps_total"] += 1
                class_report["known_gap"] += 1
                if result.valid:
                    report["known_gaps_observed"] += 1
                else:
                    report["failures"].append(
                        f"{case['case_id']}/{mutation['mutation_id']}: known-gap baseline changed"
                    )

            execution = case.get("execution_oracle")
            if execution is None:
                continue
            per_instance: list[dict[str, bool]] = []
            observations: list[frozenset[str] | None] = []
            shown = execution.get("shown_relations")
            accepted_sql = case["accepted_sql"][0]
            mutation_params = mutation.get("params", params)
            for instance_id in execution["instance_ids"]:
                setup_sql = corpus.instances[instance_id]
                expected_rows, _ = _execute(setup_sql, accepted_sql, params)
                actual_rows, observed = _execute(
                    setup_sql, mutation["sql"], mutation_params, observe_relations=shown is not None
                )
                observations.append(observed)
                comparisons = {
                    comparator: compare_rows(expected_rows, actual_rows, comparator)
                    for comparator in execution["comparators"]
                }
                report["execution_pairs"] += 1
                if comparisons.get("set") and comparisons.get("multiset") is False:
                    report["set_only_matches"] += 1
                per_instance.append(comparisons)
            _record_relation_grounding(
                report["relation_grounding"],
                f"{case['case_id']}/{mutation['mutation_id']}",
                shown,
                per_instance,
                observations,
            )
            if (
                len(per_instance) > 1
                and per_instance[0].get("multiset") is True
                and any(item.get("multiset") is False for item in per_instance[1:])
            ):
                report["data_only_coincidences"] += 1

    report["adjudication"] = dict(report["adjudication"])
    report["answerability"] = dict(report["answerability"])
    total = report["accepted_sql_total"]
    report["accepted_sql_recall"] = report["accepted_sql_passed"] / max(total, 1)
    mutations = report["deterministic_mutations_total"]
    report["deterministic_mutation_recall"] = (
        report["deterministic_mutations_detected"] / max(mutations, 1)
    )
    return report


def main() -> int:
    report = evaluate_semantic()
    print(json.dumps(report, indent=2, sort_keys=True))
    passed = (
        report["accepted_sql_recall"] == 1.0
        and report["deterministic_mutation_recall"] == 1.0
        and report["known_gaps_observed"] == report["known_gaps_total"]
        and report["set_only_matches"] >= 1
        and report["data_only_coincidences"] >= 1
        and not report["failures"]
    )
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
