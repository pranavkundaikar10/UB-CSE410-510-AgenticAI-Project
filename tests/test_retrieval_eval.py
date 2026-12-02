"""Week 4 retrieval metric: rank, precision@1, recall@2 and MRR for search_runbooks (no network)."""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from evaluation import retrieval_eval as rv  # noqa: E402


def test_metrics_arithmetic():
    m = rv.metrics([1, 2, None, 4])
    assert m == {"n": 4, "precision_at_1": 0.25, "recall_at_2": 0.5, "mrr": round((1 + 0.5 + 0 + 0.25) / 4, 4)}
    assert rv.metrics([]) == {"n": 0}


def test_family_named_query_ranks_its_runbook_first():
    for family in ("connection_pool_exhaustion", "disk_exhaustion", "dependency_failure", "deployment_regression"):
        assert rv.rank_of(family.replace("_", " "), family) == 1


def test_symptom_set_skips_out_of_scope_and_is_deterministic():
    gold = rv.gold_families()
    first, second = rv.evaluate(rv.symptom_queries(), gold), rv.evaluate(rv.symptom_queries(), gold)
    assert first["overall"] == second["overall"]
    assert "INC-005" not in first["per_incident"] and first["overall"]["n"] == 12
