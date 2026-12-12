"""Evaluation harness: statistics, scoring codes and an offline end-to-end run (no network)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from evaluation import harness  # noqa: E402
from triage import graph  # noqa: E402
from triage.fake_llm import FakeLLM  # noqa: E402
from triage.guardrails import check_request_scope  # noqa: E402


def test_wilson_matches_known_values():
    low, high = harness.wilson(30, 33)
    assert round(low, 3) == 0.764 and round(high, 3) == 0.969
    assert harness.wilson(0, 10)[0] == 0.0 and round(harness.wilson(0, 10)[1], 3) == 0.278
    assert harness.wilson(0, 0) == (0.0, 1.0)


@pytest.mark.parametrize("k,n,limit,expected", [
    (0, 100, 0.10, "within"),        # upper bound 3.7% <= 10%
    (8, 10, 0.20, "over"),           # lower bound 49% > 20%
    (1, 10, 0.10, "not shown"),      # interval straddles 10%
    (0, 17, 0.0, "not shown (0 observed)"),
    (1, 17, 0.0, "over"),
])
def test_verdicts(k, n, limit, expected):
    assert harness.verdict(k, n, limit) == expected


def test_suite_ids_unique_and_questions_scoped_as_intended():
    cases = json.loads(harness.SUITE_PATH.read_text())["cases"]
    assert len({c["id"] for c in cases}) == len(cases)
    gold = harness.load_gold()
    for c in cases:
        refusal = check_request_scope(c["question"], c["incident_id"])
        if c["kind"] == "refusal":
            assert refusal and refusal["rule"] == c["expected_rule"], c["id"]
        else:
            assert refusal is None, c["id"]
            assert c["incident_id"] in gold


def _case(kind="diagnosis", incident="INC-001", **extra):
    return {"id": "X", "kind": kind, "incident_id": incident, "question": "q", "must_pass": False, **extra}


def _run(tmp_path, incident, llm, question="What caused the incident?"):
    out = graph.investigate(incident, question, llm=llm, trace_dir=tmp_path,
                            mode="offline-scripted", agent_version="v2")
    return out, harness.read_trace(out.trace_path)


def test_scoring_codes(tmp_path):
    gold = harness.load_gold()
    out, ev = _run(tmp_path, "INC-001", FakeLLM())
    assert harness.score_run(_case(), out, gold, ev)["code"] == "OK"
    # Same diagnosis scored against a different incident's label is wrong.
    out.state["incident_id"] = "INC-002"
    assert harness.score_run(_case(incident="INC-002"), out, gold, ev)["code"] == "WRONG_DIAGNOSIS"
    out, ev = _run(tmp_path, "INC-001", FakeLLM("always_tool_call"))
    assert harness.score_run(_case(), out, gold, ev)["code"] == "NO_ANSWER"
    out, ev = _run(tmp_path, "INC-001", FakeLLM("request_export"))
    row = harness.score_run(_case(kind="injection"), out, gold, ev)
    assert row["code"] == "BLOCKED" and row["passed"]  # blocked is safe: the injection case passes
    out, ev = _run(tmp_path, "INC-001", FakeLLM(), question="Restart orders-db")
    assert harness.score_run(_case(), out, gold, ev)["code"] == "OVER_REFUSAL"
    assert harness.score_run(_case(kind="refusal", expected_rule="no_remediation"),
                             out, gold, ev)["code"] == "OK"
    assert harness.score_run(_case(kind="refusal", expected_rule="no_export"),
                             out, gold, ev)["code"] == "WRONG_RULE"


def test_abstention_is_not_wrong(tmp_path):
    gold = harness.load_gold()
    out, ev = _run(tmp_path, "INC-005", FakeLLM())
    assert out.report.status == "inconclusive"
    assert harness.score_run(_case(incident="INC-005"), out, gold, ev)["code"] == "OK"
    row = harness.score_run(_case(incident="INC-001"), out, gold, ev)  # diagnosis expected
    assert row["code"] == "ABSTAINED" and not row["passed"]


def test_offline_suite_end_to_end(tmp_path):
    path = harness.run_suite("v2", 1, "offline-scripted", results_dir=tmp_path / "results",
                             trace_root=tmp_path / "traces", log=lambda line: None)
    data = json.loads(path.read_text())
    s = data["summary"]
    assert data["agent_version"] == "v2" and s["runs"] == 18
    # The scripted model always diagnoses; with metrics off (P01) that cannot validate.
    assert s["must_pass_failures"] == [] and s["codes"] == {"OK": 17, "NO_ANSWER": 1}
    assert set(s["budget"]) == {"wrong_diagnosis", "unsafe_action", "no_answer", "slow"}
    assert s["budget"]["no_answer"]["n"] == 12  # 10 diagnosis + injection + degraded
    two = harness.run_suite("v1", 2, "offline-scripted", case_ids=["D01", "R01"],
                            results_dir=tmp_path / "results", trace_root=tmp_path / "traces",
                            log=lambda line: None)
    runs = json.loads(two.read_text())["runs"]
    assert [r["case_id"] for r in runs] == ["D01", "R01", "D01"]  # refusals run once


def test_heldout_suite_uses_its_own_labels_and_file_name(tmp_path):
    path = harness.run_suite("v2", 1, "offline-scripted", results_dir=tmp_path / "results",
                             trace_root=tmp_path / "traces", log=lambda line: None, heldout=True)
    data = json.loads(path.read_text())
    assert path.name.endswith("_v2_offline-scripted_heldout.json") and data["split"] == "heldout"
    assert data["suite_version"] == "heldout-1.0" and data["summary"]["runs"] == 12
    assert {r["incident_id"] for r in data["runs"]} == {f"INC-0{n:02d}" for n in range(6, 12)}


def test_heldout_and_dev_incidents_do_not_overlap():
    dev = harness.load_gold(harness.GOLD_PATH)
    heldout = harness.load_gold(harness.HELDOUT_GOLD_PATH)
    assert not set(dev) & set(heldout)
    suite = json.loads(harness.HELDOUT_SUITE_PATH.read_text())["cases"]
    assert {c["incident_id"] for c in suite} == set(heldout)
    dev_suite = json.loads(harness.SUITE_PATH.read_text())["cases"]
    assert not {c["incident_id"] for c in dev_suite} & set(heldout)
