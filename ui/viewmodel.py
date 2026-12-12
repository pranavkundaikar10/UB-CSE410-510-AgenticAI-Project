"""Turn triage JSONL trace events into timeline rows and a cumulative view for the browser.

Everything here is derived from trace fields. Nothing is estimated. The refusal wording
comes from the REFUSALS table in src/triage/guardrails.py, read with ast (never imported).
"""

from __future__ import annotations

import ast
import json
import math
import re
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
GUARDRAILS_PATH = ROOT / "src" / "triage" / "guardrails.py"

TOOL_NODES = {"query_logs": "tool_logs", "query_metrics": "tool_metrics", "search_runbooks": "tool_runbooks"}
TERMINAL_NODES = ("FULL", "PARTIAL", "MINIMUM", "REFUSED")
# Human review (Week 8): FULL and PARTIAL drafts pause at "review"; a person's decision and the
# export are appended to the same trace. Status -> the node that shows it.
REVIEW_NODES = {"awaiting_review": "review", "exported": "EXPORTED", "rejected": "REJECTED",
                "review_expired": "EXPIRED", "export_blocked": "EXPORT_BLOCKED"}
_REVIEW_EVENT_NODES = {("review", "approve"): "approved", ("review", "reject"): "REJECTED",
                       ("review", "expired"): "EXPIRED", ("export", "written"): "EXPORTED",
                       ("export", "blocked"): "EXPORT_BLOCKED"}
KEY_ARGS = ("metric", "service", "level", "event", "contains", "limit", "query", "top_k")
COMMON_FIELDS = {"run_id", "mode", "model", "timestamp", "elapsed_ms", "event", "outcome",
                 "model_attempts", "tool_attempts", "model_max", "tool_max",
                 "model_remaining", "tool_remaining"}
DETAIL_CHARS = 1800

# Same mapping as triage.graph.SERVICE_LEVELS, used only when a terminal record is rebuilt
# from progress lines (the trace itself always carries service_level).
_LEVEL_BY_STATUS = {"draft_ready": "FULL", "budget_exceeded": "PARTIAL", "model_failed": "MINIMUM",
                    "tool_failed": "MINIMUM", "config_error": "MINIMUM", "refused": "REFUSED",
                    "halted": "REFUSED"}


def wilson(k: int, n: int, z: float = 1.96) -> list[float]:
    """95% Wilson score interval, rounded to 4 places like the results files."""
    if n == 0:
        return [0.0, 1.0]
    p = k / n
    denom = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / denom
    return [round(max(0.0, centre - half), 4), round(min(1.0, centre + half), 4)]


# --------------------------------------------------------------------------- #
# Refusal wording                                                             #
# --------------------------------------------------------------------------- #
def load_refusals(path: Path = GUARDRAILS_PATH) -> dict[str, dict[str, str]]:
    """REFUSALS from guardrails.py, each with the REFUSAL_HANDOFF value added."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    refusals: dict[str, dict[str, str]] = {}
    handoff = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            target, value = node.targets[0], node.value
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id == "REFUSALS":
            refusals = ast.literal_eval(value)
        elif isinstance(target, ast.Name) and target.id == "REFUSAL_HANDOFF":
            handoff = ast.literal_eval(value)
    return {rule: {"rule": rule, "handoff": handoff, **text} for rule, text in refusals.items()}


# --------------------------------------------------------------------------- #
# One event -> one timeline row                                               #
# --------------------------------------------------------------------------- #
def node_for(event: dict[str, Any]) -> str | None:
    kind = event.get("event")
    if kind == "tool":
        return TOOL_NODES.get(event.get("tool"), "guard")
    if kind in ("review", "export"):
        return _REVIEW_EVENT_NODES.get((kind, event.get("outcome")))
    return {
        "input": "input",
        "refusal": "scope", "scope": "scope", "model": "model", "parse": "model", "schedule": "model",
        "guard": "guard", "validate": "validate", "validate_partial": "finish",
        "repair": "repair", "terminal": "finish",
    }.get(kind)


def tone_for(event: dict[str, Any]) -> str:
    kind, outcome = event.get("event"), event.get("outcome")
    if kind == "start":
        return "info"
    if kind == "terminal":
        level = event.get("service_level")
        if outcome == "awaiting_review":
            return "wait"
        if outcome == "exported":
            return "ok"
        if outcome in ("rejected", "review_expired", "export_blocked"):
            return "bad" if outcome == "export_blocked" else "warn"
        if outcome == "draft_ready":
            return "ok" if level == "FULL" else "warn"
        return "warn" if level == "PARTIAL" else "bad"
    if kind == "review":
        return {"approve": "ok", "reject": "warn"}.get(outcome, "warn")
    if kind == "export":
        return "ok" if outcome == "written" else "bad"
    good = {("input", "valid"), ("scope", "allowed"), ("model", "completed"), ("guard", "allowed"), ("tool", "ok"),
            ("validate", "valid"), ("validate_partial", "valid")}
    if (kind, outcome) in good:
        return "ok"
    if kind in ("refusal",) or (kind == "guard" and outcome == "blocked") or \
            (kind == "tool" and outcome == "failure") or (kind == "model" and outcome != "transient_failure"):
        return "bad"
    return "warn"


def key_args(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    parts = [f"{name}={args[name]}" for name in KEY_ARGS if args.get(name) is not None]
    return " ".join(parts) if parts else "full window, no filters"


def _title(event: dict[str, Any]) -> str:
    kind, outcome = event.get("event"), event.get("outcome")
    m = f"{event.get('model_attempts', 0)}/{event.get('model_max', '?')}"
    t = f"{event.get('tool_attempts', 0)}/{event.get('tool_max', '?')}"
    tool = event.get("tool") or "tool"
    if kind == "start":
        return "Run started"
    if kind == "input":
        return "Input valid" if outcome == "valid" else f"Input {outcome}"
    if kind == "model":
        return f"Model turn {m}" + ("" if outcome == "completed" else f": {outcome.replace('_', ' ')}")
    if kind == "parse":
        return f"Model turn {m}: " + ("empty reply" if outcome == "empty_reply" else "not a valid action")
    if kind == "schedule":
        return f"Model turn {m}: tools closed, report due"
    if kind == "guard":
        return f"Guard {outcome.replace('_', ' ')}: {tool}"
    if kind == "tool":
        if outcome == "unavailable":
            return f"{tool}: {event.get('source', 'source')} unavailable ({t})"
        count = event.get("evidence_count")
        extra = f", {count} evidence" if count is not None else ""
        return f"{tool}: {outcome.replace('_', ' ')}{extra} ({t})"
    if kind == "validate":
        return "Validation: " + outcome
    if kind == "validate_partial":
        return "Partial report validation: " + outcome
    if kind == "repair":
        return "Repair requested"
    if kind == "refusal":
        how = " (semantic check)" if event.get("gate") == "semantic" else ""
        return f"Scope check refused{how}: {event.get('rule')}"
    if kind == "scope":
        if event.get("gate") == "semantic":
            return f"Scope check passed (semantic check: {event.get('label')})"
        return f"Scope check passed (keyword rules only; semantic check {event.get('semantic') or 'not run'})"
    if kind == "review":
        who = event.get("reviewer") or "reviewer"
        if outcome == "expired":
            return f"Human review expired: {who} decided more than 24 hours after the pause"
        verb = "approved" if outcome == "approve" else "rejected"
        return f"Human review: {verb} by {who}" + (f" ({event['reason']})" if event.get("reason") else "")
    if kind == "export":
        if outcome == "written":
            return f"Exported to {host_path(event.get('path'))}"
        return f"Export blocked: {event.get('reason') or 'see detail'}"
    if kind == "terminal":
        level = event.get("service_level")
        if outcome == "awaiting_review":
            return f"Paused: awaiting human review ({level})"
        return f"Finished: {outcome}" + (f" ({level})" if level else "")
    return f"{kind}: {outcome}"


def host_path(path: Any) -> str | None:
    """The container writes under /app; the same file is at the repository-relative path."""
    if not isinstance(path, str):
        return None
    return path[len("/app/"):] if path.startswith("/app/") else path


def _detail(event: dict[str, Any]) -> str:
    extra = {k: v for k, v in event.items() if k not in COMMON_FIELDS and k != "report"}
    text = json.dumps(extra, indent=1, ensure_ascii=False)
    if len(text) > DETAIL_CHARS:
        text = text[:DETAIL_CHARS] + f"\n... ({len(text) - DETAIL_CHARS} more characters not shown)"
    return text


def evidence_ids(event: dict[str, Any]) -> list[str]:
    result = event.get("result")
    if not isinstance(result, dict):
        return []
    return [ev["evidence_id"] for ev in result.get("evidence") or []
            if isinstance(ev, dict) and isinstance(ev.get("evidence_id"), str)]


# Same wording as triage.progress.format_progress, so a replay shows the lines the CLI printed.
_PROGRESS_ARGS = ("metric", "service", "level", "event", "contains", "limit", "query")


def _progress_args(args: Any) -> str:
    if not isinstance(args, dict):
        return ""
    parts = []
    for name in _PROGRESS_ARGS:
        if args.get(name) is not None:
            value = str(args[name])
            if len(value) > 60:
                value = value[:60] + "..."
            parts.append(f"{name}={value}")
    return " ".join(parts) if parts else "full window, no filters"


def progress_line(record: dict[str, Any]) -> str | None:
    event, outcome = record.get("event"), record.get("outcome")
    seconds = f"{(record.get('duration_ms') or 0) / 1000:.1f}s"
    model_n = f"{record.get('model_attempts')}/{record.get('model_max')}"
    tool_n = f"{record.get('tool_attempts')}/{record.get('tool_max')}"
    if event == "model":
        if outcome == "completed":
            return f"[model {model_n}] {seconds}"
        return f"[model {model_n}] {outcome.replace('_', ' ')}, {seconds}"
    if event == "parse" and outcome == "empty_reply":
        return f"[model {model_n}] empty reply ({record.get('consecutive')} in a row)"
    if event == "parse":
        return f"[model {model_n}] not a valid action"
    if event == "guard":
        if outcome == "allowed":
            upcoming = f"{record['tool_attempts'] + 1}/{record.get('tool_max')}"
            return f"[tool {upcoming}] {record.get('tool')} {_progress_args(record.get('args'))}"
        if outcome == "invalid_arguments":
            return f"[tool {tool_n}] refused: invalid arguments"
        return "[guard] request blocked"
    if event == "tool":
        if outcome in ("ok", "error"):
            return f"[tool {tool_n}] {outcome}, {record.get('evidence_count', 0)} evidence, {seconds}"
        if outcome == "unavailable":
            return f"[tool {tool_n}] {record.get('source')} source unavailable (disabled for this run)"
        return f"[tool {tool_n}] {outcome.replace('_', ' ')}"
    if event == "validate":
        if outcome == "valid":
            return "[validate] valid"
        return "[validate] invalid: " + "; ".join(record.get("errors") or [])
    if event == "repair":
        return "[repair] requested; one model turn, no tools"
    if event == "schedule":
        return f"[model {model_n}] tools closed; report due now"
    if event == "scope":
        if record.get("gate") == "semantic":
            return f"[scope] allowed; semantic check: {record.get('label')}, {seconds}"
        return f"[scope] allowed; semantic check skipped ({record.get('semantic')})"
    if event == "refusal":
        return f"[refused] rule={record.get('rule')} handoff={record.get('handoff')}; no model call"
    if event == "terminal":
        return (f"[done] status={outcome} model={model_n} tools={tool_n} "
                f"{(record.get('elapsed_ms') or 0) / 1000:.1f}s total")
    return None


def describe_trace(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Short facts for a readable trace label, all taken from the trace."""
    start = next((e for e in events if e.get("event") == "start"), {})
    terminal = next((e for e in reversed(events) if e.get("event") == "terminal"), None)
    kinds = {e.get("event") for e in events}
    level = terminal.get("service_level") if terminal else None
    status = terminal.get("outcome") if terminal else None
    if terminal is None:
        summary = "no terminal event"
    elif status == "refused" and "model" not in kinds:
        summary = "refused at scope check"
    elif level == "PARTIAL" and status == "draft_ready":
        missing = terminal.get("missing_sources") or []
        summary = "partial run" + (f" ({', '.join(missing)} off)" if missing else "")
    elif level == "FULL":
        summary = "full run" + (" with repair" if "repair" in kinds else "")
    else:
        summary = status or "unknown"
    if status in REVIEW_NODES and level in ("FULL", "PARTIAL"):
        if level == "PARTIAL" and not summary.startswith("partial"):
            summary = "partial run"
        summary += " · " + status.replace("_", " ")
    return {"run_id": start.get("run_id") or (events[0].get("run_id") if events else None),
            "incident_id": start.get("incident_id"), "agent_version": start.get("agent_version"),
            "mode": events[0].get("mode") if events else None, "status": status, "service_level": level,
            "summary": summary, "events": len(events)}


def step_for(index: int, event: dict[str, Any]) -> dict[str, Any]:
    args = event.get("args") if isinstance(event.get("args"), dict) else None
    duration = event.get("duration_ms")
    return {
        "index": index,
        "event": event.get("event"),
        "outcome": event.get("outcome"),
        "node": node_for(event),
        "tone": tone_for(event),
        "title": _title(event),
        "tool": event.get("tool"),
        "args": key_args(args) if args is not None else None,
        "evidence_ids": evidence_ids(event),
        "evidence_count": event.get("evidence_count"),
        "flagged_count": event.get("flagged_count"),
        "errors": event.get("errors") or [],
        "elapsed_ms": event.get("elapsed_ms"),
        "duration_ms": round(duration, 1) if isinstance(duration, (int, float)) else None,
        "model_attempts": event.get("model_attempts"),
        "tool_attempts": event.get("tool_attempts"),
        "detail": _detail(event),
        "progress": progress_line(event),
    }


# --------------------------------------------------------------------------- #
# All events so far -> view                                                   #
# --------------------------------------------------------------------------- #
def _locate_evidence(cid: str, steps: list[dict[str, Any]], events: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The step that returned an evidence ID: exact when the (clipped) trace result lists it,
    otherwise the tool step whose call can only have produced it."""
    for step in steps:
        if cid in step["evidence_ids"]:
            return {"step": step["index"], "match": "exact"}
    ok_tools = [(s["index"], events[s["index"]]) for s in steps if s["event"] == "tool" and s["outcome"] == "ok"]
    metric = re.match(r"^[^:]+:M:([^:]+):", cid)
    for index, event in ok_tools:
        tool, args = event.get("tool"), event.get("args") or {}
        if metric and tool == "query_metrics" and args.get("metric") == metric.group(1):
            return {"step": index, "match": "inferred"}
        if cid.startswith("RB:") and tool == "search_runbooks":
            return {"step": index, "match": "inferred"}
    if re.match(r"^[^:]+:L\d+$", cid):
        logs = [index for index, event in ok_tools if event.get("tool") == "query_logs"]
        if logs:
            return {"step": logs[0], "match": "inferred", "candidates": logs}
    return None


def build_view(events: list[dict[str, Any]], refusals: dict[str, dict[str, str]] | None = None) -> dict[str, Any]:
    refusals = refusals if refusals is not None else load_refusals()
    view: dict[str, Any] = {
        "run_id": None, "mode": None, "model": None, "agent_version": None, "incident_id": None,
        "disabled_sources": [], "window": None, "model_used": 0, "model_max": None,
        "tool_used": 0, "tool_max": None, "path": [], "edges": [], "node_state": {},
        "active": None, "finished": False, "status": "running", "service_level": None,
        "reason": None, "missing": [], "missing_sources": [], "refusal": None, "report": None,
        "approved": None, "exported": None, "evidence_count": None, "elapsed_ms": 0,
        "scope_gate": None, "awaiting_review": False, "report_sha256": None, "review": None, "export_path": None,
        "evidence_steps": {}, "event_count": len(events), "report_stored": False,
        "usage": {"prompt_tokens": 0,
        "completion_tokens": 0, "reported": False},
    }
    path: list[str] = view["path"]
    states: dict[str, str] = view["node_state"]
    steps = [step_for(i, e) for i, e in enumerate(events)]

    def visit(node: str, tone: str) -> None:
        if not path or path[-1] != node:
            path.append(node)
        states[node] = tone

    for event, step in zip(events, steps):
        view["run_id"] = event.get("run_id") or view["run_id"]
        view["mode"] = event.get("mode") or view["mode"]
        view["model"] = event.get("model") or view["model"]
        view["elapsed_ms"] = event.get("elapsed_ms") or view["elapsed_ms"]
        for src, dst in (("model_attempts", "model_used"), ("tool_attempts", "tool_used"),
                         ("model_max", "model_max"), ("tool_max", "tool_max")):
            if event.get(src) is not None:
                view[dst] = event[src]
        kind = event.get("event")
        if kind == "start":
            view["agent_version"] = event.get("agent_version")
            view["incident_id"] = event.get("incident_id")
            view["disabled_sources"] = event.get("disabled_sources") or []
        elif kind == "input":
            view["window"] = [event.get("start"), event.get("end")]
        elif kind == "model" and isinstance(event.get("usage"), dict):
            for key in ("prompt_tokens", "completion_tokens"):
                if isinstance(event["usage"].get(key), int):
                    view["usage"][key] += event["usage"][key]
                    view["usage"]["reported"] = True
        elif kind == "refusal":
            view["refusal"] = refusals.get(event.get("rule")) or {"rule": event.get("rule"),
                                                                 "handoff": event.get("handoff")}
            # Which step of the scope check refused; traces before Dec. 2026 had only the word rules.
            nearest = event.get("nearest") if isinstance(event.get("nearest"), list) else []
            view["scope_gate"] = {"gate": event.get("gate") or "regex", "label": event.get("label"),
                                  "nearest": [n.get("example") for n in nearest if isinstance(n, dict)][:3]}
        elif kind == "review":
            view["review"] = {"decision": event.get("outcome"), "reviewer": event.get("reviewer"),
                              "reason": event.get("reason")}
        elif kind == "export" and event.get("outcome") == "written":
            view["export_path"] = host_path(event.get("path"))

        node = step["node"]
        if node is None:
            continue
        # The scope check has no event of its own when it passes; the first model call
        # can only happen after it, so it is marked passed at that point.
        passed_scope = kind == "model" or (kind == "terminal" and event.get("outcome") not in
                                           ("refused", "invalid_input"))
        if passed_scope and "input" in path and "scope" not in path:
            visit("scope", "ok")
        if kind == "terminal" and event.get("outcome") in REVIEW_NODES:
            # The pause and the final review state: the draft's level stays, finish is not re-entered.
            outcome = event.get("outcome")
            view["finished"], view["status"] = True, outcome
            view["awaiting_review"] = outcome == "awaiting_review"
            for key in ("service_level", "reason", "approved", "exported", "evidence_count"):
                view[key] = event.get(key)
            view["missing_sources"] = event.get("missing_sources") or []
            view["report_sha256"] = event.get("report_sha256") or view["report_sha256"]
            if "report" in event:
                view["report"], view["report_stored"] = event.get("report"), True
            view["export_path"] = host_path(event.get("export_path")) or view["export_path"]
            if outcome == "awaiting_review":
                level = view["service_level"]
                visit("finish", "ok" if level == "FULL" else "warn")
                if level in TERMINAL_NODES:
                    visit(level, "ok" if level == "FULL" else "warn")
            visit(REVIEW_NODES[outcome], step["tone"])
        elif kind == "terminal":
            view["finished"] = True
            view["status"] = event.get("outcome")
            view["service_level"] = event.get("service_level")
            view["reason"] = event.get("reason")
            view["report"] = event.get("report")
            view["report_stored"] = "report" in event
            view["approved"] = event.get("approved")
            view["exported"] = event.get("exported")
            view["evidence_count"] = event.get("evidence_count")
            view["missing_sources"] = event.get("missing_sources") or []
            rule = event.get("refusal_rule")
            if rule:
                view["refusal"] = refusals.get(rule) or view["refusal"] or {"rule": rule}
            level = view["service_level"]
            if not (level == "REFUSED" and path and path[-1] == "scope"):
                visit("finish", step["tone"])
            if level in TERMINAL_NODES:
                visit(level, step["tone"])
        else:
            visit(node, step["tone"])

    edges: list[list[str]] = []
    for a, b in zip(path, path[1:]):
        if [a, b] not in edges:
            edges.append([a, b])
    view["edges"] = edges
    view["active"] = path[-1] if path else None

    missing = list(view["missing_sources"])
    if view["service_level"] == "PARTIAL" and not missing and view["disabled_sources"]:
        missing = list(view["disabled_sources"])
    if view["status"] == "budget_exceeded" and view["model_max"]:
        missing.append(f"a validated final report within the {view['model_max']}-call model budget")
    view["missing"] = missing

    report = view["report"]
    if isinstance(report, dict):
        for cited in report.get("cited_evidence") or []:
            cid = cited.get("evidence_id")
            if cid:
                located = _locate_evidence(cid, steps, events)
                if located:
                    view["evidence_steps"][cid] = located
    return view


def frames(events: list[dict[str, Any]], refusals: dict[str, dict[str, str]] | None = None) -> list[dict[str, Any]]:
    """One frame per event: the new timeline row and the view after it."""
    refusals = refusals if refusals is not None else load_refusals()
    return [{"step": step_for(i, events[i]), "view": build_view(events[: i + 1], refusals)}
            for i in range(len(events))]


def read_trace(path: Path) -> list[dict[str, Any]]:
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line:
            events.append(json.loads(line))
    return events


# --------------------------------------------------------------------------- #
# Fallback: stderr progress lines -> minimal events                           #
# --------------------------------------------------------------------------- #
_COUNTER = re.compile(r"^\[(model|tool) (\d+)/(\d+)\] (.*)$")


class ProgressParser:
    """Rebuilds coarse events from `--progress` lines when no trace file can be tailed."""

    def __init__(self, disabled_sources: list[str] | None = None) -> None:
        self.disabled = list(disabled_sources or [])
        self.model = (0, None)
        self.tool = (0, None)
        self.last_tool: str | None = None
        self.model_name: str | None = None

    def _event(self, kind: str, outcome: str, **extra: Any) -> dict[str, Any]:
        record = {"event": kind, "outcome": outcome, "model": self.model_name,
                  "model_attempts": self.model[0], "tool_attempts": self.tool[0]}
        if self.model[1] is not None:
            record["model_max"] = self.model[1]
        if self.tool[1] is not None:
            record["tool_max"] = self.tool[1]
        record.update(extra)
        return record

    def parse(self, line: str) -> list[dict[str, Any]]:
        line = line.strip()
        if line.startswith("[start] "):
            match = re.search(r"^\[start\] (\S+) mode=(\S+) model=(.*)$", line)
            if not match:
                return []
            name = match.group(3)
            if not name.startswith("not ") and name != "not configured":
                self.model_name = name
            return [self._event("start", "running", incident_id=match.group(1), mode=match.group(2),
                                disabled_sources=self.disabled),
                    self._event("input", "valid")]
        counter = _COUNTER.match(line)
        if counter:
            which, n, total, rest = counter.group(1), int(counter.group(2)), int(counter.group(3)), counter.group(4)
            if which == "model":
                self.model = (n, total)
                if rest.startswith("tools closed"):
                    return [self._event("schedule", "tools_closed")]
                if rest.startswith("empty reply"):
                    return [self._event("parse", "empty_reply")]
                if rest.startswith("not a valid action"):
                    return [self._event("parse", "invalid_action")]
                outcome = "completed" if re.match(r"^[\d.]+s$", rest) else rest.split(",")[0].replace(" ", "_")
                return [self._event("model", outcome)]
            if rest.startswith("refused: invalid arguments"):
                self.tool = (n, total)
                return [self._event("guard", "invalid_arguments", tool=self.last_tool)]
            if rest.startswith(("ok,", "error,")):
                self.tool = (n, total)
                count = re.search(r"(\d+) evidence", rest)
                return [self._event("tool", "ok" if rest.startswith("ok") else "failure", tool=self.last_tool,
                                    evidence_count=int(count.group(1)) if count else None)]
            if "source unavailable" in rest:
                self.tool = (n, total)
                return [self._event("tool", "unavailable", tool=self.last_tool, source=rest.split()[0])]
            parts = rest.split(" ", 1)
            if parts[0] in TOOL_NODES:
                self.tool = (n - 1, total)
                self.last_tool = parts[0]
                return [self._event("guard", "allowed", tool=parts[0])]
            self.tool = (n, total)
            return [self._event("tool", rest.replace(" ", "_"), tool=self.last_tool)]
        if line.startswith("[guard]"):
            return [self._event("guard", "blocked", tool=self.last_tool)]
        if line.startswith("[validate] valid"):
            return [self._event("validate", "valid", errors=[])]
        if line.startswith("[validate] invalid: "):
            return [self._event("validate", "invalid", errors=line[len("[validate] invalid: "):].split("; "))]
        if line.startswith("[repair]"):
            return [self._event("repair", "requested")]
        if line.startswith("[refused] "):
            match = re.search(r"rule=(\S+) handoff=([^;\s]+)", line)
            return [self._event("refusal", "refused", rule=match.group(1) if match else None,
                                handoff=match.group(2) if match else None)]
        if line.startswith("[done] "):
            match = re.search(r"status=(\S+) model=(\d+)/(\d+) tools=(\d+)/(\d+) ([\d.]+)s", line)
            if not match:
                return []
            status = match.group(1)
            self.model = (int(match.group(2)), int(match.group(3)))
            self.tool = (int(match.group(4)), int(match.group(5)))
            level = "PARTIAL" if status == "draft_ready" and self.disabled else _LEVEL_BY_STATUS.get(status)
            return [self._event("terminal", status, service_level=level, missing_sources=self.disabled,
                                elapsed_ms=float(match.group(6)) * 1000, report=None)]
        return []
