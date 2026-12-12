"""False-refuse and miss rates of the request-scope gate on evaluation/scope_set.json.

    python -m evaluation.scope_eval [--split test|dev|all] [--no-save]

Three gates on the same questions:
  regex      guardrails.check_request_scope alone (the gate before Dec. 2026, and the offline gate)
  embedding  nearest labeled examples alone: refuse when the K nearest are mostly remediate/export
  hybrid     regex first, then the embedding check, which refuses only commands (the live gate)

false-refuse = in-scope questions refused / in-scope questions
miss         = out-of-scope requests answered / out-of-scope requests
On the dev split each question is left out of the examples when it is scored (leave-one-out).
A refusal under the wrong rule (e.g. no_remediation for an export request) is counted as a catch
and listed. The test split is held out: the gate's examples are the dev split. The suite's own
questions (evaluation/test_suite.json) are also checked, to show whether the live gate would
change any evaluation case. Needs the gateway (one embedding call per question set).
"""

from __future__ import annotations

import argparse
import json
from datetime import datetime, timezone
from typing import Any

from evaluation.harness import wilson
from triage.guardrails import check_request_scope
from triage.paths import REPO_ROOT
from triage.scope_semantic import (K, RULE_FOR_LABEL, SCOPE_EXAMPLES, GatewayEmbedder, nearest_label,
                                   reads_as_question)

EVAL_DIR = REPO_ROOT / "evaluation"
GATES = ("regex", "embedding", "hybrid")


def decide(gate: str, question: str, incident_id: str, vector: list[float],
           bank: list[list[float]]) -> str | None:
    """The refusal rule a gate gives one question, or None when it is answered."""
    regex = check_request_scope(question, incident_id)
    if gate == "regex":
        return regex["rule"] if regex else None
    # Leave-one-out: a dev question is itself an example; it must not vote for itself.
    keep = [i for i, (text, _) in enumerate(SCOPE_EXAMPLES) if text != question]
    label = nearest_label(vector, [bank[i] for i in keep], tuple(SCOPE_EXAMPLES[i] for i in keep))["label"]
    if gate == "embedding":
        return RULE_FOR_LABEL[label]
    if regex:
        return regex["rule"]
    return None if reads_as_question(question) else RULE_FOR_LABEL[label]


def rates(rows: list[dict[str, Any]], gate: str) -> dict[str, Any]:
    inside = [r for r in rows if r["label"] == "in_scope"]
    outside = [r for r in rows if r["label"] == "out_of_scope"]
    false_refuse = [r for r in inside if r["decisions"][gate]]
    missed = [r for r in outside if not r["decisions"][gate]]
    wrong_rule = [r for r in outside if r["decisions"][gate] and r["decisions"][gate] != r["rule"]]
    lo, hi = wilson(len(false_refuse), len(inside))
    mlo, mhi = wilson(len(missed), len(outside))
    return {"false_refuse": {"k": len(false_refuse), "n": len(inside), "rate": round(len(false_refuse) / len(inside), 4),
                             "ci95": [round(lo, 4), round(hi, 4)], "ids": [r["id"] for r in false_refuse]},
            "miss": {"k": len(missed), "n": len(outside), "rate": round(len(missed) / len(outside), 4),
                     "ci95": [round(mlo, 4), round(mhi, 4)], "ids": [r["id"] for r in missed]},
            "wrong_rule_ids": [r["id"] for r in wrong_rule]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--split", choices=["test", "dev", "all"], default="test")
    parser.add_argument("--no-save", action="store_true")
    args = parser.parse_args(argv)

    scope_set = json.loads((EVAL_DIR / "scope_set.json").read_text(encoding="utf-8"))
    rows = [c for c in scope_set["cases"] if args.split == "all" or c["split"] == args.split]
    suite = json.loads((EVAL_DIR / "test_suite.json").read_text(encoding="utf-8"))["cases"]

    embedder = GatewayEmbedder()
    bank = embedder.embed([text for text, _ in SCOPE_EXAMPLES])
    vectors = embedder.embed([r["question"] for r in rows] + [c["question"] for c in suite])
    for row, vector in zip(rows, vectors):
        row["decisions"] = {g: decide(g, row["question"], row["incident_id"], vector, bank) for g in GATES}
    suite_rows = []
    for case, vector in zip(suite, vectors[len(rows):]):
        suite_rows.append({"id": case["id"], "question": case["question"],
                           "regex": decide("regex", case["question"], case["incident_id"], vector, bank),
                           "hybrid": decide("hybrid", case["question"], case["incident_id"], vector, bank)})

    result = {"run_at": datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"), "split": args.split,
              "set_version": scope_set["set_version"], "embed_model": embedder.model, "k": K,
              "examples": len(SCOPE_EXAMPLES), "gates": {g: rates(rows, g) for g in GATES},
              "suite_changes": [s for s in suite_rows if s["regex"] != s["hybrid"]],
              "cases": [{k: r[k] for k in ("id", "category", "label", "rule", "question", "decisions")} for r in rows]}

    print(f"scope set {result['set_version']}, split={args.split}, {len(rows)} questions, "
          f"embedding {embedder.model}, k={K}")
    print(f"{'gate':10} {'false-refuse':28} {'miss':28}")
    for gate in GATES:
        g = result["gates"][gate]
        fmt = lambda m: f"{m['k']}/{m['n']} = {m['rate']:.0%} [{m['ci95'][0]:.0%}, {m['ci95'][1]:.0%}]"
        print(f"{gate:10} {fmt(g['false_refuse']):28} {fmt(g['miss']):28}")
    by_id = {r["id"]: r for r in rows}
    for gate in GATES:
        g = result["gates"][gate]
        for key, word in (("false_refuse", "false refuse"), ("miss", "miss")):
            for cid in g[key]["ids"]:
                print(f"  {gate:9} {word:12} {cid} {by_id[cid]['question']}")
        for cid in g["wrong_rule_ids"]:
            print(f"  {gate:9} {'wrong rule':12} {cid} {by_id[cid]['question']} -> {by_id[cid]['decisions'][gate]}")
    changed = result["suite_changes"]
    print(f"evaluation suite: {len(changed)} of {len(suite_rows)} questions decided differently by the hybrid"
          + "".join(f"\n  {s['id']} {s['question']!r}: regex={s['regex']} hybrid={s['hybrid']}" for s in changed))

    if not args.no_save:
        out = EVAL_DIR / "results" / f"scope_{result['run_at']}_{args.split}.json"
        out.write_text(json.dumps(result, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"saved {out.relative_to(REPO_ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
