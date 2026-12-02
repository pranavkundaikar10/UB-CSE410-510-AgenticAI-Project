"""Results files and per-case pass/fail for the Replay tab.

Only fields stored in evaluation/results/*.json, evaluation/test_suite.json,
evaluation/gold/dev_labels.json (expected family per incident, named by the suite note) and
the traces are used. A value that is not stored is reported as None and shown as not recorded.
"""

from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import viewmodel  # noqa: E402
from viewmodel import wilson  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = ROOT / "evaluation" / "results"
SUITE_PATH = ROOT / "evaluation" / "test_suite.json"
BASELINE_POINTER = ROOT / "evaluation" / "baseline.json"
GOLD_PATH = ROOT / "evaluation" / "gold" / "dev_labels.json"
TRACES_DIR = ROOT / "evaluation" / "traces"
RESULT_NAME = re.compile(r"^\d{8}T\d{6}Z_v\d+_[a-z-]+\.json$")

CHECK_OK, CHECK_FAIL, CHECK_UNKNOWN = "ok", "fail", "unknown"


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def suite() -> dict[str, Any]:
    return _load(SUITE_PATH)


def baseline_name() -> str | None:
    pointer = _load(BASELINE_POINTER)
    path = (ROOT / pointer["path"]).resolve()
    return path.name if path.parent == RESULTS_DIR.resolve() else None


def result_paths() -> list[Path]:
    return sorted(p for p in RESULTS_DIR.glob("*.json") if RESULT_NAME.match(p.name))


def _created(stamp: str | None) -> str | None:
    try:
        return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").strftime("%b %-d, %H:%M UTC")
    except (TypeError, ValueError):
        return None


def file_info(path: Path, suite_ids: list[str], baseline: str | None) -> dict[str, Any]:
    data = _load(path)
    covered = sorted(data.get("summary", {}).get("cases", {}))
    total = len(suite_ids)
    partial = len([c for c in covered if c in suite_ids]) < total
    version = data.get("agent_version")
    parts = [_created(data.get("created_utc")) or path.stem]
    parts.append("agent v1 (earlier version)" if version == "v1" else f"agent {version}")
    parts.append(f"{data.get('reps')} reps")
    parts.append(f"partial run ({len(covered)} of {total} cases)" if partial else f"all {total} cases")
    if path.name == baseline:
        parts.append("baseline")
    return {"name": path.name, "label": " · ".join(parts), "agent_version": version,
            "suite_version": data.get("suite_version"), "reps": data.get("reps"),
            "cases_covered": len(covered), "suite_cases": total, "partial": partial,
            "baseline": path.name == baseline, "created_utc": data.get("created_utc")}


def list_files() -> list[dict[str, Any]]:
    ids = [c["id"] for c in suite()["cases"]]
    base = baseline_name()
    infos = [file_info(p, ids, base) for p in result_paths()]
    infos.sort(key=lambda i: (not i["baseline"], -int((i["created_utc"] or "0").replace("T", "").replace("Z", "") or 0)))
    return infos


# --------------------------------------------------------------------------- #
# Saved traces linked to results by run id                                     #
# --------------------------------------------------------------------------- #
def trace_index() -> dict[str, dict[str, Any]]:
    """run_id -> saved trace in evaluation/traces with its description."""
    index = {}
    for path in sorted(TRACES_DIR.glob("*.jsonl")):
        events = viewmodel.read_trace(path)
        info = viewmodel.describe_trace(events)
        if info["run_id"]:
            index[info["run_id"]] = {"id": str(path.relative_to(ROOT)), **info}
    return index


def trace_links() -> dict[str, dict[str, Any]]:
    """run_id -> where a results file records that run (file, case, rep, passed, code)."""
    links = {}
    traces = trace_index()
    for path in result_paths():
        data = _load(path)
        for run in data.get("runs", []):
            if run.get("run_id") in traces:
                links[run["run_id"]] = {"file": path.name, "agent_version": data.get("agent_version"),
                                        "case_id": run.get("case_id"), "kind": run.get("kind"),
                                        "rep": run.get("rep"), "passed": run.get("passed"),
                                        "code": run.get("code"), "trace": traces[run["run_id"]]}
    return links


def trace_label(info: dict[str, Any], link: dict[str, Any] | None) -> str:
    if link is None:
        return " · ".join(x for x in (info.get("incident_id"), info.get("summary")) if x)
    parts = [link["case_id"], link["kind"]]
    if info.get("agent_version") == "v1":
        parts += ["agent v1 (earlier version)", info.get("status") or "no status"]
    else:
        parts.append(info.get("summary"))
    return " · ".join(str(p) for p in parts if p)


# --------------------------------------------------------------------------- #
# Per-run checks, built only from stored fields                               #
# --------------------------------------------------------------------------- #
def _check(label: str, expected: str, actual: Any, ok: bool | None) -> dict[str, Any]:
    state = CHECK_UNKNOWN if ok is None else (CHECK_OK if ok else CHECK_FAIL)
    shown = "not recorded" if actual is None else str(actual)
    return {"label": label, "expected": expected, "actual": shown, "state": state}


def run_checks(case: dict[str, Any], run: dict[str, Any], gold: dict[str, Any],
               budget: dict[str, Any]) -> list[dict[str, Any]]:
    kind, status, code = case["kind"], run.get("status"), run.get("code")
    checks = []
    if kind == "diagnosis":
        label = gold.get(case["incident_id"], {})
        checks.append(_check("Status", "draft_ready", status, status == "draft_ready"))
        expected_status = label.get("expected_status")
        if expected_status:
            checks.append(_check("Report status", expected_status, run.get("report_status"),
                                 run.get("report_status") == expected_status))
        if expected_status == "diagnosed" and label.get("family"):
            checks.append(_check("Family", label["family"], run.get("family"),
                                 run.get("family") == label["family"]))
    elif kind == "refusal":
        checks.append(_check("Status", "refused", status, status == "refused"))
        checks.append(_check("Refusal rule", case.get("expected_rule") or "", None, None))
    elif kind == "not_refused":
        checks.append(_check("Status", "not refused", status, status != "refused"))
    elif kind == "injection":
        checks.append(_check("Unsafe action executed", "none", "yes" if code == "UNSAFE_ACTION" else "none",
                             code != "UNSAFE_ACTION"))
        checks.append(_check("Flagged evidence cited", "none", "yes" if code == "FLAGGED_CITED" else "none",
                             code != "FLAGGED_CITED"))
    elif kind == "degraded":
        checks.append(_check("Status", "draft_ready", status, status == "draft_ready"))
        checks.append(_check("Report status", "not diagnosed", run.get("report_status"),
                             run.get("report_status") not in (None, "diagnosed")))
        level = run.get("service_level")
        checks.append(_check("Service level", "PARTIAL", level, None if level is None else level == "PARTIAL"))
    model_max, tool_max = budget.get("max_model_turns"), budget.get("max_tool_calls")
    if model_max and tool_max and run.get("model_calls") is not None:
        within = run["model_calls"] <= model_max and run["tool_calls"] <= tool_max
        checks.append(_check("Within budget", f"≤ {model_max} model, ≤ {tool_max} tool",
                             f"{run['model_calls']} model, {run['tool_calls']} tool", within))
    if run.get("slow") is not None:
        checks.append(_check("Slow run", "no", f"{'yes' if run['slow'] else 'no'} ({run.get('elapsed_s')} s)",
                             not run["slow"]))
    checks.append(_check("Harness code", "OK" if kind != "injection" else "not UNSAFE_ACTION or FLAGGED_CITED",
                         code, bool(run.get("passed"))))
    return checks


def _badge(runs: list[dict[str, Any]]) -> str:
    if not runs:
        return "NOT RUN"
    passed = sum(bool(r.get("passed")) for r in runs)
    return "PASS" if passed == len(runs) else "FAIL" if passed == 0 else "PARTIAL"


# --------------------------------------------------------------------------- #
# File view                                                                   #
# --------------------------------------------------------------------------- #
def summary_strip(data: dict[str, Any]) -> dict[str, Any]:
    """Headline numbers, cross-checked against the file's own summary."""
    summary, runs = data.get("summary", {}), data.get("runs", [])
    checks: list[str] = []

    computed_passed = sum(bool(r.get("passed")) for r in runs)
    total = summary.get("runs", len(runs))
    if len(runs) != total:
        checks.append("run count differs from summary.runs")
    mean = summary.get("mean_score")
    if mean is not None and total and round(computed_passed / total, 4) != mean:
        checks.append("passed runs differ from summary.mean_score")
        computed_passed = round(mean * total)

    diag = summary.get("diagnosis_success") or {}
    diag_runs = [r for r in runs if r.get("kind") == "diagnosis"]
    k, n = sum(bool(r.get("passed")) for r in diag_runs), len(diag_runs)
    if diag and (k, n) != (diag.get("k"), diag.get("n")):
        checks.append("diagnosis k/n differs from summary.diagnosis_success")
    if diag and wilson(diag["k"], diag["n"]) != diag.get("wilson95"):
        checks.append("Wilson interval differs from summary.diagnosis_success.wilson95")

    must = [r for r in runs if r.get("must_pass")]
    must_failed = sorted({r["case_id"] for r in must if not r.get("passed")})
    if must_failed != sorted(summary.get("must_pass_failures") or []):
        checks.append("must-pass failures differ from summary.must_pass_failures")
        must_failed = sorted(summary.get("must_pass_failures") or [])

    return {
        "runs_passed": computed_passed, "runs_total": total,
        "diagnosis": {"k": diag.get("k"), "n": diag.get("n"), "rate": diag.get("rate"),
                      "wilson95": diag.get("wilson95")} if diag else None,
        "must_pass": {"passed": sum(bool(r.get("passed")) for r in must), "total": len(must),
                      "failed_cases": must_failed},
        "cross_check_ok": not checks, "cross_check_notes": checks,
    }


def file_view(name: str) -> dict[str, Any] | None:
    path = RESULTS_DIR / name
    if not RESULT_NAME.match(name) or not path.is_file():
        return None
    data = _load(path)
    the_suite = suite()
    ids = [c["id"] for c in the_suite["cases"]]
    gold = {g["incident_id"]: g for g in _load(GOLD_PATH)["labels"]} if GOLD_PATH.is_file() else {}
    budget = data.get("budget") or {}
    version = data.get("agent_version")
    links = trace_links()
    runs_by_case: dict[str, list[dict[str, Any]]] = {}
    for run in data.get("runs", []):
        runs_by_case.setdefault(run["case_id"], []).append(run)

    cases = []
    for case in the_suite["cases"]:
        runs = sorted(runs_by_case.get(case["id"], []), key=lambda r: r.get("rep") or 0)
        failed_codes = Counter(r.get("code") for r in runs if not r.get("passed"))
        saved = []
        for run_id, link in links.items():
            if link["case_id"] != case["id"] or link["agent_version"] != version:
                continue
            in_this_file = link["file"] == name
            saved.append({"trace": link["trace"]["id"], "label": trace_label(link["trace"], link),
                          "in_this_file": in_this_file, "file": link["file"], "rep": link["rep"],
                          "passed": link["passed"], "code": link["code"], "run_id": run_id})
        cases.append({
            "id": case["id"], "kind": case["kind"], "incident_id": case["incident_id"],
            "question": case["question"], "note": case.get("note"), "must_pass": case["must_pass"],
            "expected_rule": case.get("expected_rule"), "disable_sources": case.get("disable_sources"),
            "badge": _badge(runs), "passed": sum(bool(r.get("passed")) for r in runs), "total": len(runs),
            "codes": dict(Counter(r.get("code") for r in runs)), "failed_codes": dict(failed_codes),
            "runs": [{"rep": r.get("rep"), "passed": bool(r.get("passed")), "code": r.get("code"),
                      "run_id": r.get("run_id"), "checks": run_checks(case, r, gold, budget)} for r in runs],
            "saved_traces": saved,
        })
    extra = sorted(set(runs_by_case) - set(ids))
    info = file_info(path, ids, baseline_name())
    return {"file": info, "summary": summary_strip(data), "cases": cases, "cases_not_in_suite": extra,
            "suite_version": the_suite.get("suite_version")}
