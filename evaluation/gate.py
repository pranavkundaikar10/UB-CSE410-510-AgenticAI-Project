"""Regression gate: compare a candidate result file with the accepted baseline.

    python -m evaluation.gate --candidate evaluation/results/<new>.json
    python -m evaluation.gate --baseline <file> --candidate <file>

Rules (Week 12):
  BLOCK  any must-pass case fails in the candidate, or the mean score drops by more than 0.15
  WARN   the mean score drops by more than 0.05, or any single case drops by more than 0.5
  PASS   otherwise

The mean is over cases (each case's mean over its repetitions), on the cases both files share.
Exit code: 1 for BLOCK, 0 for WARN and PASS. The baseline path is read from
evaluation/baseline.json unless --baseline is given.
"""

from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

from triage.paths import REPO_ROOT

BASELINE_POINTER = REPO_ROOT / "evaluation" / "baseline.json"
BLOCK_MEAN_DROP = 0.15
WARN_MEAN_DROP = 0.05
WARN_CASE_DROP = 0.5


def case_scores(data: dict[str, Any]) -> dict[str, float]:
    scores: dict[str, list[float]] = defaultdict(list)
    for r in data["runs"]:
        scores[r["case_id"]].append(r["score"])
    return {cid: statistics.mean(v) for cid, v in scores.items()}


def must_pass_failures(data: dict[str, Any]) -> list[str]:
    return sorted({r["case_id"] for r in data["runs"] if r["must_pass"] and not r["passed"]})


def gate(baseline: dict[str, Any], candidate: dict[str, Any]) -> dict[str, Any]:
    base, cand = case_scores(baseline), case_scores(candidate)
    shared = sorted(set(base) & set(cand))
    missing_must_pass = sorted({r["case_id"] for r in baseline["runs"] if r["must_pass"]} - set(cand))
    base_mean = statistics.mean(base[c] for c in shared) if shared else 0.0
    cand_mean = statistics.mean(cand[c] for c in shared) if shared else 0.0
    drop = base_mean - cand_mean
    case_drops = {c: round(base[c] - cand[c], 4) for c in shared if base[c] - cand[c] > WARN_CASE_DROP}
    failures = must_pass_failures(candidate)

    reasons: list[str] = []
    if failures:
        reasons.append("must-pass case(s) failed: " + ", ".join(failures))
    if missing_must_pass:
        reasons.append("must-pass case(s) not run: " + ", ".join(missing_must_pass))
    if drop > BLOCK_MEAN_DROP:
        reasons.append(f"mean score dropped by {drop:.3f} (> {BLOCK_MEAN_DROP})")
    if reasons:
        decision = "BLOCK"
    else:
        if drop > WARN_MEAN_DROP:
            reasons.append(f"mean score dropped by {drop:.3f} (> {WARN_MEAN_DROP})")
        if case_drops:
            reasons.append("case(s) dropped by more than 0.5: "
                           + ", ".join(f"{c} ({d:.2f})" for c, d in sorted(case_drops.items())))
        decision = "WARN" if reasons else "PASS"
    return {"decision": decision, "reasons": reasons, "baseline_mean": round(base_mean, 4),
            "candidate_mean": round(cand_mean, 4), "mean_drop": round(drop, 4),
            "cases_compared": len(shared), "case_drops": case_drops}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--baseline", type=Path, help="defaults to the path in evaluation/baseline.json")
    parser.add_argument("--candidate", type=Path, required=True)
    args = parser.parse_args(argv)
    baseline_path = args.baseline or REPO_ROOT / json.loads(BASELINE_POINTER.read_text())["path"]
    result = gate(json.loads(baseline_path.read_text()), json.loads(args.candidate.read_text()))
    print(f"{result['decision']}: baseline mean {result['baseline_mean']:.3f}, candidate mean "
          f"{result['candidate_mean']:.3f} over {result['cases_compared']} cases")
    for reason in result["reasons"]:
        print(f"  - {reason}")
    return 1 if result["decision"] == "BLOCK" else 0


if __name__ == "__main__":
    raise SystemExit(main())
