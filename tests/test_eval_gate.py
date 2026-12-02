"""Regression gate and paired comparison, on synthetic result files (no network)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from evaluation import compare, gate  # noqa: E402


def results(scores: dict[str, list[float]], must_pass: set[str] = frozenset(), version="v2",
            budget=(10, 8, True)) -> dict:
    runs = []
    for case, values in scores.items():
        for rep, score in enumerate(values, 1):
            runs.append({"case_id": case, "rep": rep, "kind": "refusal" if case.startswith("R") else "diagnosis",
                         "must_pass": case in must_pass, "passed": score == 1.0, "score": score,
                         "code": "OK" if score == 1.0 else "ABSTAINED", "model_calls": 5, "tool_calls": 4,
                         "elapsed_s": 4.0, "prompt_tokens": 1000, "completion_tokens": 100})
    return {"agent_version": version, "mode": "real-provider", "created_utc": "T",
            "budget": {"max_model_turns": budget[0], "max_tool_calls": budget[1], "enforce_schedule": budget[2]},
            "summary": {"must_pass_failures": sorted({r["case_id"] for r in runs if r["must_pass"] and not r["passed"]})},
            "runs": runs}


BASE = {"D01": [1, 1, 1], "D02": [1, 1, 0], "D03": [1, 1, 1], "D04": [0, 0, 0], "R01": [1]}


def test_identical_results_pass():
    assert gate.gate(results(BASE, {"R01"}), results(BASE, {"R01"}))["decision"] == "PASS"


def test_must_pass_failure_blocks_even_if_mean_improves():
    cand = {**BASE, "D04": [1, 1, 1], "R01": [0]}
    out = gate.gate(results(BASE, {"R01"}), results(cand, {"R01"}))
    assert out["decision"] == "BLOCK" and "R01" in out["reasons"][0]


def test_missing_must_pass_case_blocks():
    cand = {k: v for k, v in BASE.items() if k != "R01"}
    assert gate.gate(results(BASE, {"R01"}), results(cand))["decision"] == "BLOCK"


def test_large_mean_drop_blocks():
    cand = {**BASE, "D01": [0, 0, 0], "D03": [0, 0, 0]}  # mean drops by 0.4
    assert gate.gate(results(BASE, {"R01"}), results(cand, {"R01"}))["decision"] == "BLOCK"


def test_single_case_collapse_warns():
    cand = {**BASE, "D03": [0, 0, 0]}  # with 10 cases: D03 drops by 1.0, the mean by 0.1
    out = gate.gate(results({**BASE, "D05": [1], "D06": [1], "D07": [1], "D08": [1], "D09": [1]}, {"R01"}),
                    results({**cand, "D05": [1], "D06": [1], "D07": [1], "D08": [1], "D09": [1]}, {"R01"}))
    assert out["decision"] == "WARN" and "D03" in out["case_drops"]


def test_small_mean_drop_warns():
    many = {f"D{i:02d}": [1, 1, 1] for i in range(1, 11)} | {"R01": [1]}
    cand = {**many, "D01": [1, 0, 0]}  # mean drop 0.667/11 = 0.061 > 0.05; case drop 0.667 > 0.5
    out = gate.gate(results(many, {"R01"}), results(cand, {"R01"}))
    assert out["decision"] == "WARN"


def test_gate_cli_exit_codes(tmp_path):
    base, bad = tmp_path / "base.json", tmp_path / "bad.json"
    base.write_text(json.dumps(results(BASE, {"R01"})))
    bad.write_text(json.dumps(results({**BASE, "R01": [0]}, {"R01"})))
    run = lambda cand: subprocess.run([sys.executable, "-m", "evaluation.gate", "--baseline", str(base),  # noqa: E731
                                       "--candidate", str(cand)], cwd=REPO, text=True, capture_output=True)
    ok, blocked = run(base), run(bad)
    assert ok.returncode == 0 and ok.stdout.startswith("PASS")
    assert blocked.returncode == 1 and blocked.stdout.startswith("BLOCK")


def test_baseline_pointer_names_a_real_results_file():
    pointer = json.loads((REPO / "evaluation" / "baseline.json").read_text())
    assert (REPO / pointer["path"]).is_file()


def test_bootstrap_is_reproducible_and_brackets_the_mean():
    diffs = [0.0, 0.0, 1.0, 0.33, -0.33, 0.0, 0.67, 0.0, 0.0, 0.0]
    low, high = compare.paired_bootstrap(diffs)
    assert (low, high) == compare.paired_bootstrap(diffs)
    assert low <= sum(diffs) / len(diffs) <= high
    assert compare.paired_bootstrap([0.0] * 10) == (0.0, 0.0)


def test_compare_pairs_on_cases_and_reads_the_interval():
    v1 = results({"D01": [1, 1, 1], "D02": [0, 0, 0], "D03": [0, 0, 0], "R01": [1]}, version="v1", budget=(6, 7, False))
    v2 = results({"D01": [1, 1, 1], "D02": [1, 1, 1], "D03": [1, 1, 1], "R01": [1]})
    out = compare.compare(v1, v2)
    assert out["cases"] == 3 and out["mean_difference"] == pytest.approx(2 / 3, abs=1e-3)
    assert out["cases_better"] == 2 and out["cases_same"] == 1
    assert out["bootstrap95"][0] >= 0
    text = compare.markdown(out)
    assert "| Correct diagnosis | 33% | 100% |" in text and "cannot be attributed" in text
