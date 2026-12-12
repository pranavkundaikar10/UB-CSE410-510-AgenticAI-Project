"""Week 4: retrieval quality of search_runbooks, measured against the gold incident families.

    python -m evaluation.retrieval_eval [--traces evaluation/results/<run>.json]

Two query sets, both scored on the four in-scope incidents (INC-005 has no relevant runbook):
  symptom  incident titles and the suite's diagnosis questions: symptom words only, no family names.
           Deterministic; the hardest case, because symptoms (5xx errors) are shared across families.
  agent    the search_runbooks queries the agent actually sent during a live evaluation run.

Metrics: precision@1 (the correct runbook is ranked first), recall@2 (it is in the default top_k=2),
and MRR (mean reciprocal rank). INC-005 is reported separately: retrieval always returns the best
lexical match, so "nothing relevant" is handled downstream (the validator requires the cited
runbook's family to equal the report family, so an irrelevant runbook cannot support a diagnosis).
"""

from __future__ import annotations

import argparse
import json
import statistics
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from triage.paths import REPO_ROOT
from triage.tools.runbooks import load_runbooks, rank

EVAL_DIR = REPO_ROOT / "evaluation"


def gold_families() -> dict[str, str]:
    labels = json.loads((EVAL_DIR / "gold" / "dev_labels.json").read_text())["labels"]
    return {g["incident_id"]: g["family"] for g in labels}


def rank_of(query: str, family: str) -> int | None:
    """1-based rank of the first runbook of `family`, or None if it is not returned."""
    for i, (_, _, book) in enumerate(rank(query, load_runbooks()), 1):
        if book.family == family:
            return i
    return None


def metrics(ranks: list[int | None]) -> dict[str, Any]:
    n = len(ranks)
    if n == 0:
        return {"n": 0}
    return {"n": n,
            "precision_at_1": round(sum(r == 1 for r in ranks) / n, 4),
            "recall_at_2": round(sum(r is not None and r <= 2 for r in ranks) / n, 4),
            "mrr": round(statistics.mean(1 / r if r else 0.0 for r in ranks), 4)}


def symptom_queries() -> list[tuple[str, str]]:
    manifest = json.loads((REPO_ROOT / "fixtures" / "manifest.json").read_text())
    suite = json.loads((EVAL_DIR / "test_suite.json").read_text())["cases"]
    dev = {g["incident_id"] for g in json.loads((EVAL_DIR / "gold" / "dev_labels.json").read_text())["labels"]}
    # Development incidents only: the Week 4 measurement; held-out incidents are not used here.
    queries = [(i["incident_id"], i["title"]) for i in manifest["incidents"] if i["incident_id"] in dev]
    queries += [(c["incident_id"], c["question"]) for c in suite if c["kind"] == "diagnosis"]
    return queries


def agent_queries(results_file: Path) -> list[tuple[str, str]]:
    data = json.loads(results_file.read_text())
    out = []
    for run in data["runs"]:
        for line in (REPO_ROOT / run["trace"]).read_text().splitlines():
            event = json.loads(line)
            if event["event"] == "guard" and event["outcome"] == "allowed" and event.get("tool") == "search_runbooks":
                out.append((run["incident_id"], event["args"]["query"]))
    return out


def evaluate(queries: list[tuple[str, str]], gold: dict[str, str]) -> dict[str, Any]:
    rows = []
    for incident, query in queries:
        family = gold[incident]
        if family == "out_of_scope":
            continue
        rows.append({"incident_id": incident, "query": query, "family": family, "rank": rank_of(query, family)})
    per_incident = {inc: metrics([r["rank"] for r in rows if r["incident_id"] == inc])
                    for inc in sorted({r["incident_id"] for r in rows})}
    return {"overall": metrics([r["rank"] for r in rows]), "per_incident": per_incident, "rows": rows}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--traces", type=Path, help="a live results file whose agent queries to score")
    args = parser.parse_args(argv)
    gold = gold_families()
    result: dict[str, Any] = {"created_utc": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"),
                              "symptom": evaluate(symptom_queries(), gold)}
    if args.traces:
        result["agent"] = evaluate(agent_queries(args.traces), gold)
        result["agent"]["source"] = str(args.traces)
    out = EVAL_DIR / "results" / f"retrieval_{result['created_utc']}.json"
    out.write_text(json.dumps(result, indent=1) + "\n")
    for name in ("symptom", "agent"):
        if name in result:
            m = result[name]["overall"]
            print(f"{name:8s} n={m['n']:3d}  P@1={m['precision_at_1']:.0%}  R@2={m['recall_at_2']:.0%}  MRR={m['mrr']:.2f}")
            for inc, pm in result[name]["per_incident"].items():
                print(f"         {inc}  n={pm['n']:2d}  P@1={pm['precision_at_1']:.0%}  MRR={pm['mrr']:.2f}")
    print(f"Written: {out.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
