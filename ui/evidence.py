"""Static evaluation data for the Evidence tab, read from committed files only."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

from viewmodel import wilson  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
BASELINE_POINTER = ROOT / "evaluation" / "baseline.json"
RESULTS_DIR = ROOT / "evaluation" / "results"
SUITE_PATH = ROOT / "evaluation" / "test_suite.json"
BUDGET_DOC = ROOT / "docs" / "failure_budget.md"


def _rel(path: Path) -> str:
    return str(path.relative_to(ROOT))


def _budget_doc_rows(text: str) -> dict[int, dict[str, str]]:
    rows = {}
    for line in text.splitlines():
        match = re.match(r"^\|\s*(\d+)\s*\|(.+?)\|(.+?)\|(.+?)\|\s*$", line)
        if match:
            clean = lambda s: re.sub(r"\*\*", "", s).strip()
            rows[int(match.group(1))] = {"item": clean(match.group(2)), "budget": clean(match.group(3)),
                                         "reasoning": clean(match.group(4))}
    return rows


def _comparison_paths() -> tuple[Path, Path] | None:
    found = sorted(RESULTS_DIR.glob("comparison_v1_*_vs_v2_*.json"))
    if not found:
        return None
    path = found[-1]
    return path, path.with_suffix(".md")


def load_evidence() -> dict[str, Any]:
    pointer = json.loads(BASELINE_POINTER.read_text(encoding="utf-8"))
    baseline_path = (ROOT / pointer["path"]).resolve()
    if RESULTS_DIR.resolve() not in baseline_path.parents:
        raise ValueError("baseline pointer leaves evaluation/results")
    results = json.loads(baseline_path.read_text(encoding="utf-8"))
    suite = json.loads(SUITE_PATH.read_text(encoding="utf-8"))
    suite_cases = {case["id"]: case for case in suite.get("cases", [])}
    summary = results["summary"]

    passed: dict[str, list[int]] = {}
    for run in results.get("runs", []):
        tally = passed.setdefault(run["case_id"], [0, 0])
        tally[0] += 1 if run.get("passed") else 0
        tally[1] += 1

    cases = []
    for case_id, case in summary["cases"].items():
        k, n = passed.get(case_id, [0, 0])
        info = suite_cases.get(case_id, {})
        cases.append({
            "id": case_id, "kind": case.get("kind"), "must_pass": case.get("must_pass"),
            "incident_id": info.get("incident_id"), "question": info.get("question"),
            "runs": case.get("runs"), "passed": k, "n": n, "mean_score": case.get("mean_score"),
            "codes": case.get("codes", {}), "wilson95": wilson(k, n),
        })

    doc_rows = _budget_doc_rows(BUDGET_DOC.read_text(encoding="utf-8"))
    budget = []
    for key, row in sorted(summary.get("budget", {}).items(), key=lambda item: item[1].get("row", 0)):
        doc = doc_rows.get(row.get("row"), {})
        budget.append({"key": key, **row, "budget_text": doc.get("budget"),
                       "reasoning": doc.get("reasoning")})

    comparison = None
    paths = _comparison_paths()
    if paths:
        data = json.loads(paths[0].read_text(encoding="utf-8"))
        caveat = None
        if paths[1].exists():
            for line in paths[1].read_text(encoding="utf-8").splitlines():
                if line.startswith("v1 and v2 differ"):
                    caveat = line.strip()
        comparison = {"source": _rel(paths[0]), "source_md": _rel(paths[1]), **data, "caveat": caveat}

    diag = summary.get("diagnosis_success", {})
    return {
        "source": _rel(baseline_path),
        "pointer_note": pointer.get("note"),
        "suite_note": suite.get("note"),
        "suite_version": results.get("suite_version"),
        "agent_version": results.get("agent_version"),
        "mode": results.get("mode"),
        "reps": results.get("reps"),
        "created_utc": results.get("created_utc"),
        "budget_limits": results.get("budget"),
        "runs": summary.get("runs"),
        "mean_score": summary.get("mean_score"),
        "codes": summary.get("codes"),
        "diagnosis_success": diag,
        "diagnosis_cases": sum(1 for c in cases if c["kind"] == "diagnosis"),
        "latency_s": summary.get("latency_s"),
        "must_pass_failures": summary.get("must_pass_failures"),
        "cases": cases,
        "budget": budget,
        "budget_doc": _rel(BUDGET_DOC),
        "comparison": comparison,
    }
