"""Quality gates for the versioned semantic evaluation foundation."""

from __future__ import annotations

import json

import pytest
from evals.semantic_corpus import CORPUS_PATH, INSTANCES_PATH, load_semantic_corpus
from evals.semantic_run import (
    _execute,
    _record_relation_grounding,
    compare_rows,
    evaluate_semantic,
)


def test_v1_corpus_is_governed_and_covers_initial_slices():
    corpus = load_semantic_corpus()

    assert corpus.schema_version == 1
    assert len(corpus.cases) >= 12
    assert len(corpus.instances) >= 2
    assert {case["adjudication"]["status"] for case in corpus.cases} >= {
        "accepted",
        "disputed",
    }
    assert {case["answerability"] for case in corpus.cases} == {
        "answerable",
        "ambiguous",
        "unanswerable",
    }
    mutation_classes = {
        mutation["class"] for case in corpus.cases for mutation in case.get("mutations", [])
    }
    assert mutation_classes >= {
        "missing_filter",
        "swapped_filter",
        "wrong_aggregation",
        "wrong_time_grain",
        "missing_distinct",
        "wrong_top_k_order",
        "wrong_limit",
        "missing_group_dimension",
        "fanout",
    }


def test_set_and_multiset_comparators_remain_distinct():
    expected = [("paid",), ("pending",)]
    duplicate = [("paid",), ("paid",), ("pending",)]

    assert compare_rows(expected, duplicate, "set")
    assert not compare_rows(expected, duplicate, "multiset")
    assert not compare_rows(expected, list(reversed(expected)), "ordered")
    with pytest.raises(ValueError, match="unknown result comparator"):
        compare_rows(expected, duplicate, "invented")


def test_semantic_smoke_gate_and_known_gap_baseline():
    report = evaluate_semantic()

    assert report["accepted_sql_recall"] == 1.0
    assert report["deterministic_mutation_recall"] == 1.0
    assert report["known_gaps_total"] == report["known_gaps_observed"] == 0
    assert report["set_only_matches"] >= 1
    assert report["data_only_coincidences"] >= 2
    assert report["required_ambiguities"] >= 3
    assert report["failures"] == []


def test_loader_rejects_duplicate_case_ids(tmp_path):
    raw = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    raw["cases"].append(raw["cases"][0])
    corpus_path = tmp_path / "corpus.json"
    corpus_path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(ValueError, match="duplicate semantic case_id"):
        load_semantic_corpus(corpus_path, INSTANCES_PATH)


def test_report_counts_grounding_only_when_evidence_is_measured():
    grounding = evaluate_semantic()["relation_grounding"]
    details = {case["candidate_id"]: case for case in grounding["candidates"]}

    assert grounding["measured"] == 3
    assert grounding["unmeasured"] == 1
    assert grounding["all_result_matches"] == grounding["measured_result_matches"] == 1
    assert grounding["grounded_result_matches"] == 1
    assert grounding["ungrounded_result_matches"] == 0
    assert details["intent-distinct-005/remove-distinct"]["reason"] == "no_relation_evidence"
    assert details["intent-top-k-006/expand-top-k"]["status"] == "grounded"
    # Matches on one fixture only, and reads an unshown table.
    fanout = details["known-gap-fanout-009/join-fanout"]
    assert fanout["status"] == "ungrounded"
    assert fanout["unshown_relations"] == ["line_items"]
    assert not fanout["result_match"]


def test_fixture_read_observation_follows_cte_and_subquery_not_alias_or_setup():
    setup = (
        "CREATE TABLE orders (id INTEGER)",
        "CREATE TABLE line_items (id INTEGER)",
        "CREATE TABLE customers (id INTEGER)",
        "INSERT INTO line_items VALUES (1)",
        "SELECT * FROM customers",
    )
    sql = (
        "WITH orders AS (SELECT id FROM line_items) "
        "SELECT COUNT(*) FROM (SELECT id FROM orders) AS x"
    )
    rows, reads = _execute(setup, sql, {}, observe_relations=True)

    assert rows == [(1,)]
    assert reads == {"line_items"}
    assert _execute(setup, "SELECT count(*) FROM orders", {}, observe_relations=True)[1] == {
        "orders"
    }
    assert _execute(setup, "SELECT 1", {}, observe_relations=True)[1] == set()
    assert _execute(setup, "SELECT 1", {})[1] is None


def test_fixture_observation_cannot_reuse_setup_statement_cache_or_certify_views():
    query = "SELECT count(*) FROM orders"
    setup = ("CREATE TABLE orders (id INTEGER)", query)
    assert _execute(setup, query, {}, observe_relations=True)[1] == {"orders"}
    view = (*setup, "CREATE VIEW order_view AS SELECT id FROM orders")
    assert _execute(view, "SELECT id FROM order_view", {}, observe_relations=True)[1] is None
    temp = (*setup, "CREATE TEMP TABLE orders (id INTEGER)")
    assert _execute(temp, query, {}, observe_relations=True)[1] is None


def test_same_rows_from_unshown_relation_do_not_get_grounded_credit():
    setup = ("CREATE TABLE mirror (id INTEGER)", "INSERT INTO mirror VALUES (2)")
    rows, reads = _execute(setup, "SELECT id FROM mirror", {}, observe_relations=True)
    summary = {
        "all_result_matches": 0,
        "measured": 0,
        "unmeasured": 0,
        "measured_result_matches": 0,
        "grounded_result_matches": 0,
        "ungrounded_result_matches": 0,
        "candidates": [],
    }
    comparisons = [{"multiset": compare_rows([(2,)], rows, "multiset")}]
    _record_relation_grounding(summary, "unshown", ["orders"], comparisons, [reads])
    _record_relation_grounding(summary, "empty-shown", [], comparisons, [frozenset()])
    _record_relation_grounding(summary, "absent-evidence", None, comparisons, [frozenset()])
    _record_relation_grounding(summary, "unresolved", ["orders"], comparisons, [None])

    assert summary["all_result_matches"] == 4
    assert summary["measured_result_matches"] == 2
    assert summary["grounded_result_matches"] == 1
    assert summary["ungrounded_result_matches"] == 1
    assert summary["candidates"][2]["reason"] == "no_relation_evidence"
    assert summary["candidates"][3]["reason"] == "unsupported_fixture_scope"


@pytest.mark.parametrize("shown", [None, "orders", [""], ["orders", "ORDERS"]])
def test_loader_rejects_invalid_evidence_annotation(tmp_path, shown):
    raw = json.loads(CORPUS_PATH.read_text(encoding="utf-8"))
    execution = next(case["execution_oracle"] for case in raw["cases"] if "execution_oracle" in case)
    execution["shown_relations"] = shown
    corpus_path = tmp_path / "corpus.json"
    corpus_path.write_text(json.dumps(raw), encoding="utf-8")

    with pytest.raises(ValueError, match="execution_oracle.shown_relations"):
        load_semantic_corpus(corpus_path, INSTANCES_PATH)
