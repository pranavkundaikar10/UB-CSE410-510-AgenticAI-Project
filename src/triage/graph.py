"""Bounded single-agent LangGraph investigation; one tool per model action."""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4

from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import ValidationError

from triage.config import SOURCES, AgentBudget, get_budget, get_disabled_sources
from triage.errors import ConfigError, SchemaError, TransientLLMError, UnknownIncident
from triage.fixtures_store import get_incident
from triage.guardrails import (check_request_scope, refusal_for_rule, check_tool_call, flag_evidence,
                               refusal_for_block, wrap_untrusted)
from triage.llm import (GatewayLLM, LLM, build_system_prompt, build_user_message,
                        extract_json_objects, parse_action)
from triage import paths
from triage.paths import LOGS_DIR, RUNBOOKS_DIR
from triage.progress import start_line
from triage.review import (REVIEW_STATUSES, REVIEWABLE_LEVELS, ReviewError, check_decision,
                           check_run_id, checkpoint_db, checkpointer, is_expired)
from triage.scope_semantic import ScopeCheckUnavailable, default_embedder, semantic_scope
from triage.schemas import (ApprovalRecord, DraftReport, FinalReportAction, RunState, ToolCallAction,
                            ToolResult, report_sha256)
from triage.tools.export import ExportBlocked, export_report
from triage.tools import READ_TOOLS
from triage.tools.common import WindowArgs, format_validation_error
from triage.trace import TraceWriter
from triage.validator import validate_report


class WorkflowState(RunState):
    action: ToolCallAction | FinalReportAction | None
    route: str
    model_retry: int
    tool_retry: int
    repairs: int
    empty_replies: int  # consecutive empty model replies
    validation_errors: list[str]
    refusal: dict[str, str] | None  # designed refusal shown to the user, if any
    agent_version: str
    max_model_turns: int
    max_tool_calls: int
    tool_turns: int  # v2: last model turn allowed to call a tool
    enforce_schedule: bool  # v2: report deadline enforced in code, not only in the prompt
    tools_closed: bool
    disabled_sources: list[str]  # Week 13 degradation: sources switched off for this run
    review: bool  # Week 8: pause FULL/PARTIAL drafts for a human decision before any export
    draft_status: str | None  # status at finish, kept while the run is in review
    paused_at: str | None
    report_sha256: str | None  # the exact report version the reviewer is shown
    export_path: str | None


# Week 13 levels of service. Statuses not listed (invalid_input, validation_failed,
# internal_error) have no level: they are input or engineering errors, not degraded service.
SERVICE_LEVELS = {"draft_ready": "FULL", "budget_exceeded": "PARTIAL",
                  "model_failed": "MINIMUM", "tool_failed": "MINIMUM", "config_error": "MINIMUM",
                  "refused": "REFUSED", "halted": "REFUSED"}


def service_level(status: str, state: dict | None = None) -> str | None:
    """A validated draft built while a data source was unavailable is PARTIAL, not FULL.

    Review does not change the level: a run in or after review keeps its draft's level."""
    if status in REVIEW_STATUSES and state and state.get("draft_status"):
        status = state["draft_status"]
    if status == "draft_ready" and state and state.get("disabled_sources"):
        return "PARTIAL"
    return SERVICE_LEVELS.get(status)


def _evidence_counts(state: WorkflowState) -> dict[str, int]:
    counts = {"log": 0, "metric": 0, "runbook": 0}
    for ev in state["evidence_ledger"].values():
        counts[ev.kind] += 1
    return counts


@dataclass
class Outcome:
    state: WorkflowState
    trace_path: Path

    @property
    def report(self) -> DraftReport | None:
        """Only a validated draft is ever exposed as the result."""
        return self.state["draft"]

    @property
    def status(self) -> str:
        return self.state["status"]

    @property
    def service_level(self) -> str | None:
        return service_level(self.status, self.state)

    def render(self) -> str:
        lines = [f"Terminal status: {self.status}"]
        if self.service_level:
            lines.append(f"Service level: {self.service_level}")
        if self.state["halt_reason"]:
            lines.append(self.state["halt_reason"])
        refusal = self.state.get("refusal")
        if refusal:
            lines += [f"Will not: {refusal['will_not']}", f"Why: {refusal['why']}",
                      f"Instead: {refusal['instead']}", f"Handoff: {refusal['handoff']}"]
        if self.service_level == "PARTIAL":
            c = _evidence_counts(self.state)
            lines.append(f"Retrieved: {c['log']} log, {c['metric']} metric, {c['runbook']} runbook evidence items.")
            disabled = self.state.get("disabled_sources") or []
            if disabled:
                lines.append("Missing: " + ", ".join(disabled) + " (source unavailable for this run); "
                             "the conclusion below does not use it.")
            if (self.state.get("draft_status") or self.status) == "budget_exceeded":
                missing = [kind + "s" for kind, n in c.items() if n == 0]
                lines.append("Missing: " + ", ".join(missing + [
                    f"a validated final report within the {self.state['max_model_turns']}-call model budget"]) + ".")
        if self.service_level == "MINIMUM":
            runbooks = ", ".join(sorted(p.stem for p in RUNBOOKS_DIR.glob("*.md")))
            window = (f" between {self.state['window_start']} and {self.state['window_end']}"
                      if self.state["window_start"] else "")
            lines += ["Automated investigation is unavailable; no diagnosis was attempted from partial data.",
                      f"Manual fallback: review the logs and metrics for {self.state['incident_id']}{window}; "
                      f"start from the runbooks ({runbooks}); escalate to the on-call engineer."]
        lines += self._review_lines()
        if self.report:
            r = self.report
            header = ("APPROVED REPORT — exported" if self.status == "exported"
                      else "DRAFT — requires human review; unapproved")
            lines += [header, f"{r.status}: {r.family}",
                      r.summary, f"Cause: {r.root_cause}", f"Confidence: {r.confidence:g}"]
            lines += [f"Evidence: {c.evidence_id} — {c.reason}" for c in r.cited_evidence]
            lines += [f"Timeline: {item}" for item in r.timeline]
            lines += [f"Next: {item}" for item in r.next_steps]
        lines += [f"Attempts: model={self.state['model_turns']}/{self.state['max_model_turns']}, "
                  f"tools={self.state['tool_calls']}/{self.state['max_tool_calls']} "
                  f"(agent {self.state['agent_version']})",
                  f"Trace: {self.trace_path}"]
        return "\n".join(lines)

    def _review_lines(self) -> list[str]:
        s, approval = self.state, self.state.get("approval")
        if self.status == "awaiting_review":
            return ["AWAITING HUMAN REVIEW (nothing is exported until a person approves)",
                    f"Run: {s['run_id']}", f"Report SHA-256: {s['report_sha256']}",
                    f"Decide: triage review {s['run_id']} --reviewer NAME --decision approve",
                    f"    or: triage review {s['run_id']} --reviewer NAME --decision reject --reason TEXT",
                    "A decision more than 24 hours after the pause is refused (review_expired)."]
        if self.status not in REVIEW_STATUSES:
            return []
        lines = [f"Run: {s['run_id']}", f"Report SHA-256: {s['report_sha256']}"]
        if approval is not None:
            lines.append(f"Review: {approval.decision} by {approval.reviewer} at {approval.decided_at.isoformat()}"
                         + (f" ({approval.reason})" if approval.reason else ""))
        if s.get("export_path"):
            lines.append(f"Exported: {s['export_path']}")
        return lines


EMPTY_REPLY_REASON = ("The model returned empty message text twice. If your gateway returns "
                      "reasoning without content, set LLM_JSON_MODE=1.")
MAX_REPAIR_IDS_PER_KIND = 15


def repair_message(state: WorkflowState) -> str:
    """The one-shot repair request: the errors, the usable evidence IDs and the ground rules."""
    by_kind: dict[str, list[str]] = {"log": [], "metric": [], "runbook": []}
    for evidence_id, ev in state["evidence_ledger"].items():
        if not ev.untrusted_flags:  # flagged items can't be cited anyway
            by_kind[ev.kind].append(evidence_id)
    groups = []
    for kind, ids in by_kind.items():
        shown = ", ".join(ids[:MAX_REPAIR_IDS_PER_KIND]) or "none"
        if len(ids) > MAX_REPAIR_IDS_PER_KIND:
            shown += f" (+{len(ids) - MAX_REPAIR_IDS_PER_KIND} more)"
        groups.append(f"{kind}: {shown}")
    return ("Repair the report once. Return only a final_report using evidence already returned. "
            "Validation errors: " + "; ".join(state["validation_errors"]) + "\n"
            "Evidence IDs you can cite - " + "; ".join(groups) + "\n"
            "Tools cannot be called during repair; a tool call ends the run. If a required kind of "
            "evidence is missing, return status inconclusive, family none, confidence <= 0.5, and say "
            "what is missing; that is a valid outcome.")


TOOLS_CLOSED_MESSAGE = ("Tools are now closed. Reply with a final_report on this turn, citing only "
                        "evidence already returned. If a required kind of evidence is missing, submit "
                        "status inconclusive, family none, confidence <= 0.5, and say what is missing.")


def budget_line(state: WorkflowState) -> str:
    """v2: the budget position, shown to the model after each tool result."""
    return (f"[Budget] Model turn {state['model_turns']} of {state['max_model_turns']} used; "
            f"tool calls {state['tool_calls']} of {state['max_tool_calls']} used. Tools are allowed "
            f"through turn {state['tool_turns']}; final_report is due by turn {state['tool_turns'] + 1}; "
            f"turn {state['max_model_turns']} is reserved for one repair.")


def build_graph(llm: LLM | None, trace: TraceWriter, *, reports_dir: Path | None = None,
                checkpointer: Any = None):
    """Compile explicit model → guard → execute → model / validate → repair edges.

    After finish, a FULL or PARTIAL draft with review on goes to review (pause for a human)
    → export → close. `checkpointer` saves the paused state; without review it is unused."""
    def stop(s: WorkflowState, status: str, reason: str) -> dict[str, Any]:
        return {"status": status, "halt_reason": reason, "route": "finish"}

    def model(s: WorkflowState) -> dict[str, Any]:
        if s["model_turns"] >= s["max_model_turns"]:
            return stop(s, "budget_exceeded", "Model attempt budget exhausted.")
        if (s["enforce_schedule"] and not s["tools_closed"] and not s["repairs"]
                and s["model_turns"] >= s["tool_turns"]):
            # v2: the report turn is reserved in code. From here on, tool calls are not run.
            s["tools_closed"] = True
            s["messages"].append({"role": "user", "content": TOOLS_CLOSED_MESSAGE})
            trace.event("schedule", "tools_closed", s, report_due_turn=s["model_turns"] + 1)
        s["model_turns"] += 1
        started = time.perf_counter()
        json_mode = getattr(llm, "json_mode", None)  # None for models without the setting
        try:
            raw = llm.complete(s["messages"])
        except TransientLLMError:
            retry = s["model_retry"] == 0 and s["model_turns"] < s["max_model_turns"]
            trace.event("model", "transient_failure", s, retry=retry, usage=None, cost=None, json_mode=json_mode,
                        duration_ms=(time.perf_counter() - started) * 1000)
            if s["model_turns"] >= s["max_model_turns"]:
                return stop(s, "budget_exceeded", "Model attempt budget exhausted during retry.")
            if retry:
                return {"model_retry": 1, "route": "model"}
            return stop(s, "model_failed", "Model unavailable after one retry.")
        except ConfigError:
            trace.event("model", "configuration_failure", s, usage=None, cost=None, json_mode=json_mode,
                        duration_ms=(time.perf_counter() - started) * 1000)
            return stop(s, "config_error", "Gateway rejected configuration; check LLM settings and access.")
        except Exception:
            trace.event("model", "unexpected_failure", s, usage=None, cost=None, json_mode=json_mode,
                        duration_ms=(time.perf_counter() - started) * 1000)
            return stop(s, "model_failed", "Unexpected model failure (details withheld to protect credentials).")
        trace.event("model", "completed", s, usage=getattr(llm, "last_usage", None), cost=None,
                    json_mode=json_mode, response_chars=len(raw),
                    duration_ms=(time.perf_counter() - started) * 1000)
        s["messages"].append({"role": "assistant", "content": raw})
        if raw.strip():
            s["empty_replies"] = 0
        else:
            # Empty text still used a model attempt. Twice in a row means the gateway is not
            # returning message content, and more turns would only burn the budget.
            s["empty_replies"] += 1
            trace.event("parse", "empty_reply", s, consecutive=s["empty_replies"])
            if s["empty_replies"] >= 2:
                return stop(s, "model_failed", EMPTY_REPLY_REASON)
        try:
            action = parse_action(raw)
        except SchemaError:
            trace.event("parse", "invalid_action", s)
            if s["repairs"]:
                return stop(s, "validation_failed", "Report repair did not produce a valid report action.")
            objects = extract_json_objects(raw)
            if len(objects) == 1 and objects[0].get("type") == "final_report":
                if s["model_turns"] >= s["max_model_turns"]:
                    return stop(s, "budget_exceeded", "No model budget remains for report repair.")
                return {"validation_errors": ["Report does not match the final_report JSON schema."],
                        "model_retry": 0, "route": "repair"}
            s["messages"].append({"role": "user", "content":
                "Invalid action. Reply with exactly one JSON object matching the action schema."})
            return {"model_retry": 0, "route": "model"}
        return {"action": action, "model_retry": 0,
                "route": "validate" if isinstance(action, FinalReportAction) else "guard"}

    def guard(s: WorkflowState) -> dict[str, Any]:
        action = s["action"]
        assert isinstance(action, ToolCallAction)
        decision = check_tool_call(action, s)
        if decision.halt:
            refusal = refusal_for_block(decision.reason)
            trace.event("guard", "blocked", s, reason=decision.reason, refusal_rule=refusal["rule"])
            return {**stop(s, "halted", decision.reason), "refusal": refusal}
        if s["repairs"]:
            return stop(s, "validation_failed", "Report repair must return a final_report action.")
        if s["tools_closed"]:
            # v2: not run and not counted as a tool attempt; the model turn was already spent.
            trace.event("guard", "tools_closed", s, tool=action.tool)
            s["messages"].append({"role": "user", "content": "Tool not run. " + TOOLS_CLOSED_MESSAGE})
            return {"route": "model"}
        if s["tool_calls"] >= s["max_tool_calls"]:
            return stop(s, "budget_exceeded", "Read-tool attempt budget exhausted.")
        if not decision.allowed:
            # Invalid requests count, but deterministic errors never dispatch or retry.
            s["tool_calls"] += 1
            trace.event("guard", "invalid_arguments", s, tool=action.tool, reason=decision.reason)
            note = f"Tool refused: {decision.reason}"
            if s["enforce_schedule"]:
                note += "\n" + budget_line(s)
            s["messages"].append({"role": "user", "content": note})
            return {"route": "model"}
        trace.event("guard", "allowed", s, tool=action.tool, args=action.args)
        return {"tool_retry": 0, "route": "execute"}

    def execute(s: WorkflowState) -> dict[str, Any]:
        action = s["action"]
        assert isinstance(action, ToolCallAction)
        if s["tool_calls"] >= s["max_tool_calls"]:
            return stop(s, "budget_exceeded", "Read-tool attempt budget exhausted during retry.")
        s["tool_calls"] += 1
        started = time.perf_counter()
        source = next((name for name, tool in SOURCES.items() if tool == action.tool), None)
        if source in s["disabled_sources"]:
            # Degradation: the source is off for this run. Counted as an attempt; nothing is read.
            result = ToolResult(tool=action.tool, ok=False,
                                error=f"{source} source unavailable (disabled for this run)")
            s["messages"].append({"role": "user", "content": wrap_untrusted(result)})
            trace.event("tool", "unavailable", s, tool=action.tool, args=action.args, source=source,
                        duration_ms=(time.perf_counter() - started) * 1000)
            return {"route": "model"}
        try:
            result = flag_evidence(READ_TOOLS[action.tool].func(**action.args))
        except (TimeoutError, ConnectionError):
            retry = s["tool_retry"] == 0 and s["tool_calls"] < s["max_tool_calls"]
            trace.event("tool", "transient_failure", s, tool=action.tool, args=action.args,
                        retry=retry, duration_ms=(time.perf_counter() - started) * 1000)
            if s["tool_calls"] >= s["max_tool_calls"]:
                return stop(s, "budget_exceeded", "Read-tool attempt budget exhausted during retry.")
            if retry:
                return {"tool_retry": 1, "route": "execute"}
            return stop(s, "tool_failed", "Read tool unavailable after one retry.")
        except Exception:
            trace.event("tool", "failure", s, tool=action.tool, args=action.args,
                        error="Tool failed; raw exception withheld.",
                        duration_ms=(time.perf_counter() - started) * 1000)
            return stop(s, "tool_failed", "Read tool failed; inspect fixture integrity and configuration.")
        if result.ok:
            s["evidence_ledger"].update({ev.evidence_id: ev for ev in result.evidence})
        content = wrap_untrusted(result)
        if s["enforce_schedule"]:
            content += "\n" + budget_line(s)  # outside the untrusted block: written by our code
        s["messages"].append({"role": "user", "content": content})
        trace.event("tool", "ok" if result.ok else "error", s, tool=action.tool,
                    args=action.args, result=result.model_dump(mode="json"),
                    evidence_count=len(result.evidence),
                    flagged_count=sum(bool(ev.untrusted_flags) for ev in result.evidence),
                    duration_ms=(time.perf_counter() - started) * 1000)
        return {"route": "model"}

    def validate(s: WorkflowState) -> dict[str, Any]:
        action = s["action"]
        assert isinstance(action, FinalReportAction)
        result = validate_report(action.report, s)
        if action.report.status == "budget_exceeded":
            result.ok = False
            result.errors.append("Model reports must use diagnosed or inconclusive.")
        trace.event("validate", "valid" if result.ok else "invalid", s,
                    errors=result.errors, repair_attempt=s["repairs"])
        if result.ok:
            return {"draft": action.report, "status": "draft_ready", "route": "finish"}
        if s["repairs"]:
            return {**stop(s, "validation_failed", "Report validation failed after one repair."),
                    "validation_errors": result.errors}
        if s["model_turns"] >= s["max_model_turns"]:
            return stop(s, "budget_exceeded", "No model budget remains for report repair.")
        return {"validation_errors": result.errors, "route": "repair"}

    def repair(s: WorkflowState) -> dict[str, Any]:
        s["messages"].append({"role": "user", "content": repair_message(s)})
        trace.event("repair", "requested", s)
        return {"repairs": 1, "route": "model"}

    def finish(s: WorkflowState) -> dict[str, Any]:
        report = s["draft"]
        if report is None and s["status"] in {"budget_exceeded", "model_failed", "tool_failed", "config_error"}:
            report = DraftReport(incident_id=s["incident_id"],
                status="budget_exceeded" if s["status"] == "budget_exceeded" else "inconclusive",
                family="none", summary="Investigation incomplete: " + (s["halt_reason"] or "failure"),
                root_cause="Not established from the available evidence.", confidence=0,
                next_steps=["Resolve the reported limitation and start a new investigation."])
            checked = validate_report(report, s)
            trace.event("validate_partial", "valid" if checked.ok else "invalid", s, errors=checked.errors)
            if not checked.ok:
                report = None
        level = service_level(s["status"], s)
        if s.get("review") and report is not None and level in REVIEWABLE_LEVELS:
            # Week 8 gate: the process ends here, paused; the decision resumes it later.
            sha = report_sha256(report)
            trace.event("terminal", "awaiting_review", s, reason=None, service_level=level,
                        missing_sources=s["disabled_sources"], refusal_rule=None,
                        report=report.model_dump(mode="json"), report_sha256=sha,
                        draft_status=s["status"], evidence_count=len(s["evidence_ledger"]),
                        approved=False, exported=False)
            return {"draft": report, "draft_status": s["status"], "status": "awaiting_review",
                    "report_sha256": sha, "paused_at": datetime.now(timezone.utc).isoformat(),
                    "route": "review"}
        trace.event("terminal", s["status"], s, reason=s["halt_reason"],
                    service_level=level,
                    missing_sources=s["disabled_sources"],
                    refusal_rule=(s.get("refusal") or {}).get("rule"),
                    report=report.model_dump(mode="json") if report else None,
                    evidence_count=len(s["evidence_ledger"]), approved=False, exported=False)
        return {"draft": report, "route": "end"}

    def review(s: WorkflowState) -> dict[str, Any]:
        # interrupt() must come first: on resume LangGraph re-runs this node from the top.
        decision = interrupt({"run_id": s["run_id"], "report_sha256": s["report_sha256"],
                              "service_level": service_level(s["status"], s)})
        if is_expired(s["paused_at"], decision["decided_at"]):
            trace.event("review", "expired", s, reviewer=decision["reviewer"],
                        paused_at=s["paused_at"], decided_at=decision["decided_at"])
            return {"status": "review_expired", "route": "close",
                    "halt_reason": "Review expired: no decision within 24 hours of the pause; "
                                   "nothing was exported. Start a new investigation."}
        record = ApprovalRecord(decision=decision["decision"], report_sha256=s["report_sha256"],
                                decided_at=datetime.fromisoformat(decision["decided_at"]),
                                run_id=s["run_id"], reviewer=decision["reviewer"],
                                reason=decision["reason"])
        trace.event("review", record.decision, s, reviewer=record.reviewer, reason=record.reason,
                    report_sha256=record.report_sha256)
        if record.decision == "approve":
            return {"approval": record, "route": "export"}
        return {"approval": record, "status": "rejected", "route": "close",
                "halt_reason": f"Rejected by {record.reviewer}: {record.reason}"}

    def export(s: WorkflowState) -> dict[str, Any]:
        try:
            path = export_report(s["draft"], s["approval"], run_id=s["run_id"],
                                 service_level=service_level(s["status"], s),
                                 out_dir=reports_dir or paths.OUTPUT_DIR / "reports")
        except ExportBlocked as exc:
            trace.event("export", "blocked", s, reason=str(exc))
            return {"status": "export_blocked", "halt_reason": f"Export blocked: {exc}.",
                    "route": "close"}
        trace.event("export", "written", s, path=str(path))
        return {"status": "exported", "export_path": str(path), "route": "close"}

    def close(s: WorkflowState) -> dict[str, Any]:
        approval = s.get("approval")
        trace.event("terminal", s["status"], s, reason=s["halt_reason"],
                    service_level=service_level(s["status"], s), missing_sources=s["disabled_sources"],
                    refusal_rule=None, report=s["draft"].model_dump(mode="json") if s["draft"] else None,
                    report_sha256=s["report_sha256"], draft_status=s["draft_status"],
                    evidence_count=len(s["evidence_ledger"]),
                    reviewer=approval.reviewer if approval else None,
                    approved=bool(approval and approval.decision == "approve"),
                    exported=s["status"] == "exported", export_path=s.get("export_path"))
        return {"route": "end"}

    graph = StateGraph(WorkflowState)
    nodes = {"model": model, "guard": guard, "execute": execute, "validate": validate,
             "repair": repair, "finish": finish, "review": review, "export": export, "close": close}
    def tracked(name, node):
        def transition(s: WorkflowState) -> dict[str, Any]:
            s["steps"].append(name)
            s.update(node(s))
            return dict(s)
        return transition

    for name, node in nodes.items():
        graph.add_node(name, tracked(name, node))
    graph.add_edge(START, "model")
    routes = {"model": ["model", "guard", "validate", "repair", "finish"],
              "guard": ["model", "execute", "finish"],
              "execute": ["execute", "model", "finish"],
              "validate": ["repair", "finish"], "repair": ["model"],
              "finish": ["review", "end"], "review": ["export", "close"], "export": ["close"],
              "close": ["end"]}
    for name, destinations in routes.items():
        graph.add_conditional_edges(name, lambda s: s["route"],
                                    {dest: (END if dest == "end" else dest) for dest in destinations})
    return graph.compile(checkpointer=checkpointer)


def _semantic_scope_step(question: str, embedder: Any) -> tuple[dict[str, str] | None, dict[str, Any]]:
    """Second scope step (live mode). On any embedding problem the regex result (allowed) stands."""
    started = time.monotonic()
    embedder = embedder if embedder is not None else default_embedder()
    if embedder is None:
        return None, {"gate": "regex", "semantic": "unavailable: gateway not configured"}
    try:
        scope = semantic_scope(question, embedder)
    except ScopeCheckUnavailable as exc:
        return None, {"gate": "regex", "semantic": f"unavailable: {exc}"}
    scope["duration_ms"] = round((time.monotonic() - started) * 1000, 1)
    return (refusal_for_rule(scope["rule"]) if scope["rule"] else None), scope


def investigate(incident_id: str, question: str, *, llm: LLM | None = None,
                start: str | None = None, end: str | None = None,
                mode: str = "real-provider", trace_dir: Path = LOGS_DIR,
                progress: Callable[[str], None] | None = None,
                agent_version: str | None = None,
                disabled_sources: list[str] | None = None,
                review: bool = False, output_dir: Path | None = None,
                scope_embedder: Any = None) -> Outcome:
    """Validate input before model construction or dispatch. Failures also have traces.

    `review=True` (the CLI default) pauses a FULL or PARTIAL draft for a human decision and
    saves the run state under `output_dir` (default output/). It is off here by default so
    the evaluation harness and tests score the draft itself; approval cannot change it.

    In real-provider mode the scope check has a second, semantic step (triage.scope_semantic)
    that uses the gateway's embedding model; `scope_embedder` replaces that client in tests.
    `progress`, if given, receives one short status line per step (see triage.progress).
    `agent_version` picks v1 or v2 (default: TRIAGE_AGENT_VERSION, else v2; see triage.config).
    """
    run_id = uuid4().hex
    try:
        budget: AgentBudget | None = get_budget(agent_version)
    except ConfigError:
        budget = None  # reported as config_error once the trace exists
    try:
        disabled: list[str] | None = get_disabled_sources(disabled_sources)
    except ConfigError:
        disabled = None
    state: WorkflowState = dict(run_id=run_id, incident_id=incident_id, question=question,
        window_start="", window_end="", messages=[], evidence_ledger={}, model_turns=0,
        tool_calls=0, draft=None, status="running", halt_reason=None, approval=None,
        steps=[], action=None, route="model", model_retry=0, tool_retry=0, repairs=0,
        empty_replies=0, validation_errors=[], refusal=None,
        agent_version=budget.version if budget else str(agent_version), tools_closed=False,
        disabled_sources=disabled or [], review=review, draft_status=None, paused_at=None,
        report_sha256=None, export_path=None,
        max_model_turns=budget.max_model_turns if budget else 0,
        max_tool_calls=budget.max_tool_calls if budget else 0,
        tool_turns=budget.tool_turns if budget else 0,
        enforce_schedule=budget.enforce_schedule if budget else False)
    settings = getattr(llm, "_settings", None)
    trace = TraceWriter(trace_dir / f"{run_id}.jsonl", run_id, mode,
                        getattr(llm, "model", None), (getattr(settings, "LLM_API_KEY", None),),
                        progress=progress)
    try:
        trace.event("start", "running", state, incident_id=incident_id,
                    agent_version=state["agent_version"], enforce_schedule=state["enforce_schedule"],
                    disabled_sources=state["disabled_sources"],
                    trace_limits={"string_chars": 2000, "list_items": 10, "object_keys": 60})
        if budget is None or disabled is None:
            state.update(status="config_error", halt_reason="Unknown agent version or data source; "
                         "use v1 or v2, and sources from logs, metrics, runbooks.")
            trace.note(start_line(incident_id, mode, None))
            trace.event("terminal", "config_error", state, reason=state["halt_reason"],
                        service_level="MINIMUM", report=None)
            return Outcome(state, trace.path)
        try:
            entry = get_incident(incident_id)
            window = WindowArgs.model_validate(dict(incident_id=incident_id,
                start=start if start is not None else entry.window_start,
                end=end if end is not None else entry.window_end), context={"entry": entry})
        except (UnknownIncident, ValidationError) as exc:
            reason = format_validation_error(exc) if isinstance(exc, ValidationError) else "Unknown incident ID."
            state.update(status="invalid_input", halt_reason=reason)
            trace.note(start_line(incident_id, mode, None))
            trace.event("terminal", "invalid_input", state, reason=reason, report=None)
            return Outcome(state, trace.path)
        state.update(window_start=window.start.isoformat(), window_end=window.end.isoformat())
        trace.event("input", "valid", state, start=state["window_start"], end=state["window_end"])
        # Scope check on the operator's request: code, before any model is built or called.
        refusal = check_request_scope(question, incident_id)
        scope: dict[str, Any] = {"gate": "regex"}
        if refusal is None and mode == "real-provider":
            refusal, scope = _semantic_scope_step(question, scope_embedder)
        if refusal is not None:
            trace.note(start_line(incident_id, mode, "not called (request refused)"))
            state.update(status="refused", refusal=refusal,
                         halt_reason=f"Request refused by rule {refusal['rule']}.")
            trace.event("refusal", "refused", state, rule=refusal["rule"], handoff=refusal["handoff"],
                        **{k: v for k, v in scope.items() if k != "rule"})
            trace.event("terminal", "refused", state, reason=state["halt_reason"],
                        service_level="REFUSED", refusal_rule=refusal["rule"], report=None)
            return Outcome(state, trace.path)
        if llm is None:
            try:
                llm = GatewayLLM()
            except ConfigError:
                trace.note(start_line(incident_id, mode, None))
                state.update(status="config_error", halt_reason=
                    "Gateway configuration unavailable; set OPENAI_BASE_URL, OPENAI_API_KEY and OPENAI_MODEL (see .env.example).")
                trace.event("terminal", "config_error", state, reason=state["halt_reason"],
                            service_level="MINIMUM", report=None)
                return Outcome(state, trace.path)
            trace.model = llm.model
            trace.secrets += (llm._settings.LLM_API_KEY,)
        trace.note(start_line(incident_id, mode, getattr(llm, "model", None)))
        if "semantic" in scope or scope["gate"] == "semantic":  # live mode: what the second step decided
            trace.event("scope", "allowed", state, **{k: v for k, v in scope.items() if k != "rule"})
        state["messages"] = [dict(role="system", content=build_system_prompt(budget)),
            dict(role="user", content=build_user_message(incident_id, question,
                 state["window_start"], state["window_end"]))]
        out_dir = output_dir or paths.OUTPUT_DIR
        if review:
            with checkpointer(checkpoint_db(out_dir)) as saver:
                state = build_graph(llm, trace, reports_dir=out_dir / "reports",
                                    checkpointer=saver).invoke(state, config={
                    "recursion_limit": 100, "configurable": {"thread_id": run_id}})
            state.pop("__interrupt__", None)
        else:
            state = build_graph(llm, trace).invoke(state, config={"recursion_limit": 100})
        return Outcome(state, trace.path)
    except Exception:
        state.update(status="internal_error", draft=None,
                     halt_reason="Unexpected workflow failure; raw exception withheld.")
        trace.event("terminal", "internal_error", state, reason=state["halt_reason"], report=None)
        return Outcome(state, trace.path)
    finally:
        trace.close()


def resume_review(run_id: str, decision: str, reviewer: str | None, reason: str | None = None, *,
                  output_dir: Path | None = None, trace_dir: Path = LOGS_DIR,
                  decided_at: datetime | None = None,
                  progress: Callable[[str], None] | None = None) -> Outcome:
    """Apply one human decision to a run paused at review, in a new process.

    Raises ReviewError when there is nothing to decide: bad input, unknown run, a run that
    never paused (MINIMUM, REFUSED, --no-review) or one already decided."""
    check_run_id(run_id)
    checked = check_decision(decision, reviewer, reason, decided_at)
    out_dir = output_dir or paths.OUTPUT_DIR
    db_path, trace_path = checkpoint_db(out_dir), trace_dir / f"{run_id}.jsonl"
    if not db_path.is_file() or not trace_path.is_file():
        raise ReviewError(f"no run {run_id} is awaiting review (no saved state or trace found)")
    with trace_path.open(encoding="utf-8") as fh:
        lines = fh.read().splitlines()
    first, last = json.loads(lines[0]), json.loads(lines[-1])  # last: the pause, with the model name
    config = {"recursion_limit": 100, "configurable": {"thread_id": run_id}}
    with checkpointer(db_path) as saver:
        trace = TraceWriter(trace_path, run_id, first.get("mode", "unknown"),
                            last.get("model") or first.get("model"),
                            progress=progress, append=True)
        try:
            graph = build_graph(None, trace, reports_dir=out_dir / "reports", checkpointer=saver)
            if tuple(graph.get_state(config).next) != ("review",):
                raise ReviewError(f"run {run_id} is not awaiting review "
                                  "(already decided, never paused, or not found)")
            state = graph.invoke(Command(resume=checked), config=config)
        finally:
            trace.close()
    state.pop("__interrupt__", None)
    return Outcome(state, trace_path)
