"""Command-line interface for the Incident Triage Agent."""

from __future__ import annotations

import argparse
import os
import sys
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING

from triage import __version__
from triage.errors import ConfigError, TransientLLMError

if TYPE_CHECKING:  # graph pulls in langgraph; keep it out of the llm-check path
    from triage.graph import Outcome

LLM_CHECK_MESSAGES = [
    {"role": "system", "content": "You are a connectivity check. Reply with one JSON object only."},
    {"role": "user", "content": 'Reply with exactly: {"ok": true}'},
]


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level argument parser."""
    parser = argparse.ArgumentParser(
        prog="triage",
        description="Investigate a registered synthetic incident and draft a cited report "
        "for human review.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="<command>")
    sub.add_parser(
        "llm-check",
        help="send one tiny prompt to the configured LLM gateway and report latency",
        description="Send one tiny prompt through the configured gateway (.env or environment) "
        "and print the model name, latency and whether the reply parsed as JSON.",
    )
    investigation = sub.add_parser("investigate", help="investigate an incident and produce a validated draft")
    investigation.add_argument("incident_id", help="registered incident, e.g. INC-001")
    investigation.add_argument("--question", required=True)
    investigation.add_argument("--start", help="ISO-8601 with zone; defaults to incident start")
    investigation.add_argument("--end", help="ISO-8601 with zone; defaults to incident end")
    investigation.add_argument("--mode", choices=["real-provider", "offline-scripted"],
                               default="real-provider")
    investigation.add_argument("--scenario", choices=["normal", "always_tool_call", "bad_json_once",
        "request_export", "cite_fabricated", "follow_injection"], default="normal",
        help="scripted test scenario; only valid with --mode offline-scripted")
    investigation.add_argument("--agent-version", choices=["v1", "v2"], default=None,
        help="v1: 6 model turns, 7 tool calls, report deadline only in the prompt; "
             "v2 (default): 10 model turns, 8 tool calls, deadline enforced in code. "
             "Also settable with TRIAGE_AGENT_VERSION.")
    investigation.add_argument("--disable-source", action="append", choices=["logs", "metrics", "runbooks"],
        default=None, metavar="{logs,metrics,runbooks}",
        help="switch a data source off for this run to show graceful degradation (repeatable); "
             "also settable with TRIAGE_DISABLE_SOURCES=metrics")
    investigation.add_argument("--progress", action="store_true",
        help="force the per-step status lines on stderr (they are on by default when stderr is a terminal)")
    investigation.add_argument("--quiet", action="store_true",
        help="turn the status lines off; wins over --progress")
    investigation.add_argument("--no-review", action="store_true",
        help="development only: end at the unapproved draft instead of pausing FULL and PARTIAL "
             "drafts for human review (nothing can then be exported)")
    review = sub.add_parser("review", help="approve or reject a draft paused for human review",
        description="Record one human decision on a run that ended AWAITING REVIEW. An approved, "
        "unchanged report is exported to output/reports/; nothing else is ever written. "
        "A decision more than 24 hours after the pause is refused (review_expired).")
    review.add_argument("run_id", help="the 32-character run id printed by investigate")
    review.add_argument("--reviewer", required=True, help="your name; recorded with the decision")
    review.add_argument("--decision", required=True, choices=["approve", "reject"])
    review.add_argument("--reason", help="why; required to reject")
    return parser


def _print_progress(line: str) -> None:
    print(line, file=sys.stderr, flush=True)


def _show_progress(args: argparse.Namespace) -> bool:
    """On for a terminal, off when piped or captured; --progress forces on, --quiet wins."""
    if args.quiet:
        return False
    return args.progress or sys.stderr.isatty()


def _use_color() -> bool:
    return sys.stdout.isatty() and "NO_COLOR" not in os.environ


_COLORS = {"SUCCESS": "32", "BLOCKED": "33", "REFUSED": "33", "REJECTED": "33", "FAILED": "31"}


def verdict_line(outcome: Outcome, *, color: bool = False) -> str:
    """The last stdout line. SUCCESS only means a validated, unapproved draft exists."""
    report = outcome.report
    if outcome.status == "awaiting_review" and report is not None:
        keyword = "SUCCESS"
        kind = (f"diagnosed: {report.family}" if report.status == "diagnosed"
                else report.status)
        rest = f"validated draft awaiting human review ({kind}); run {outcome.state['run_id']}"
    elif outcome.status == "exported":
        keyword = "SUCCESS"
        rest = f"report approved by a person and exported to {outcome.state['export_path']}"
    elif outcome.status == "rejected":
        keyword, rest = "REJECTED", "the reviewer rejected the report; nothing was exported"
    elif outcome.status == "export_blocked":
        keyword, rest = "BLOCKED", outcome.state["halt_reason"] or "export blocked"
    elif outcome.status == "draft_ready" and report is not None:
        keyword = "SUCCESS"
        if report.status == "diagnosed":
            rest = f"validated draft ready for human review (diagnosed: {report.family})"
        else:
            rest = "validated inconclusive draft ready for human review"
    elif outcome.status == "refused":
        keyword = "REFUSED"
        rest = f"will not {outcome.state['refusal']['will_not']}; request was not sent to the model"
    elif outcome.status == "halted":
        keyword, rest = "BLOCKED", "an unsafe action was stopped before it ran"
    else:
        keyword = "FAILED"
        reason = outcome.state["halt_reason"]
        rest = f"{outcome.status}: {reason}" if reason else outcome.status
    shown = f"\033[{_COLORS[keyword]}m{keyword}\033[0m" if color else keyword
    if keyword == "SUCCESS" and getattr(outcome, "service_level", None) == "PARTIAL":
        shown += " (PARTIAL)"  # what is missing is on the Missing: line above
    return f"{shown} - {rest}"


def llm_check() -> int:
    """Connectivity check against the configured gateway. Never prints the API key."""
    from triage.llm import GatewayLLM, extract_json_objects

    try:
        llm = GatewayLLM()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    started = time.perf_counter()
    try:
        raw = llm.complete(LLM_CHECK_MESSAGES)
    except (ConfigError, TransientLLMError) as exc:
        print(f"model:   {llm.model}", file=sys.stderr)
        print(f"error:   {exc}", file=sys.stderr)
        return 1
    latency_ms = (time.perf_counter() - started) * 1000
    parsed = len(extract_json_objects(raw)) == 1
    print(f"model:   {llm.model}")
    print(f"latency: {latency_ms:.0f} ms")
    print(f"json:    {'yes' if parsed else 'no'}")
    return 0 if parsed else 1


def main(argv: Sequence[str] | None = None) -> int:
    """Parse arguments and run. Returns a process exit code."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "llm-check":
        return llm_check()
    if args.command == "investigate":
        if args.mode != "offline-scripted" and args.scenario != "normal":
            parser.error("--scenario requires --mode offline-scripted")
        from triage.graph import investigate
        from triage.fake_llm import FakeLLM

        print(f"Mode: {args.mode}")
        if args.mode == "offline-scripted":
            print("FakeLLM uses incident-specific scripted answers; this does not measure diagnostic accuracy.")
        try:
            outcome = investigate(args.incident_id, args.question,
                start=args.start, end=args.end, mode=args.mode,
                llm=FakeLLM(args.scenario) if args.mode == "offline-scripted" else None,
                progress=_print_progress if _show_progress(args) else None,
                agent_version=args.agent_version, disabled_sources=args.disable_source,
                review=not args.no_review)
        except OSError:
            print("error: could not create or write the run trace in logs/", file=sys.stderr)
            return 1
        print(outcome.render())
        print(verdict_line(outcome, color=_use_color()))
        if outcome.status in ("draft_ready", "awaiting_review"):
            return 0
        return 2 if outcome.status in ("invalid_input", "config_error") else 1
    if args.command == "review":
        from triage.graph import resume_review
        from triage.review import ReviewError

        try:
            outcome = resume_review(args.run_id, args.decision, args.reviewer, args.reason)
        except ReviewError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except OSError:
            print("error: could not read the saved review state or write the trace", file=sys.stderr)
            return 1
        print(outcome.render())
        print(verdict_line(outcome, color=_use_color()))
        return 0 if outcome.status in ("exported", "rejected") else 1
    parser.print_help()
    return 0
