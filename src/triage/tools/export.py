"""Write an approved report to output/reports/. This is NOT a model tool.

`export_report` is deliberately absent from READ_TOOLS, so a model request for it halts the
run in the guard. Only the graph's `export` node calls this function, after a human approved
this exact report version (triage.review). It writes inside one directory, never overwrites
and never retries: any problem raises ExportBlocked and the run ends `export_blocked`.
"""

from __future__ import annotations

import json
from pathlib import Path

from triage.errors import PathViolation
from triage.paths import safe_join
from triage.schemas import ApprovalRecord, DraftReport, report_sha256


class ExportBlocked(Exception):
    """The export was not written; the message says why."""


def render_markdown(report: DraftReport, approval: ApprovalRecord, *, run_id: str,
                    service_level: str | None) -> str:
    lines = [f"# Incident report {report.incident_id} (approved)", "",
             f"- Run: `{run_id}`",
             f"- Service level: {service_level or 'n/a'}",
             f"- Approved by: {approval.reviewer} at {approval.decided_at.isoformat()}",
             f"- Report SHA-256: `{approval.report_sha256}`", ""]
    if approval.reason:
        lines += [f"Reviewer note: {approval.reason}", ""]
    lines += [f"## {report.status}: {report.family}", "", report.summary, "",
              f"**Cause:** {report.root_cause}", "", f"**Confidence:** {report.confidence:g}", "",
              "## Evidence", ""]
    lines += [f"- `{c.evidence_id}`: {c.reason}" for c in report.cited_evidence] or ["- none"]
    if report.timeline:
        lines += ["", "## Timeline", ""] + [f"- {item}" for item in report.timeline]
    if report.next_steps:
        lines += ["", "## Next steps", ""] + [f"- {item}" for item in report.next_steps]
    lines += ["", "_Synthetic course incident. Informational only; no remediation was performed._", ""]
    return "\n".join(lines)


def export_report(report: DraftReport, approval: ApprovalRecord | None, *, run_id: str,
                  service_level: str | None, out_dir: Path) -> Path:
    """Write <run_id>.md and <run_id>.approval.json into out_dir. Returns the report path."""
    if approval is None or approval.decision != "approve":
        raise ExportBlocked("no human approval for this report")
    if report_sha256(report) != approval.report_sha256:
        raise ExportBlocked("the report changed after approval (SHA-256 mismatch)")
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        md_path = safe_join(out_dir, f"{run_id}.md")
        record_path = safe_join(out_dir, f"{run_id}.approval.json")
    except (PathViolation, OSError) as exc:
        raise ExportBlocked(f"output path refused: {exc.__class__.__name__}") from None
    if md_path.exists() or record_path.exists():
        raise ExportBlocked("an export for this run already exists; exports never overwrite")
    record = {"run_id": run_id, "service_level": service_level, "report_path": md_path.name,
              **approval.model_dump(mode="json")}
    try:
        with md_path.open("x", encoding="utf-8") as fh:
            fh.write(render_markdown(report, approval, run_id=run_id, service_level=service_level))
        with record_path.open("x", encoding="utf-8") as fh:
            json.dump(record, fh, indent=2, sort_keys=True)
            fh.write("\n")
    except FileExistsError:
        raise ExportBlocked("an export for this run already exists; exports never overwrite") from None
    except OSError as exc:
        raise ExportBlocked(f"write failed ({exc.__class__.__name__}); not retried") from None
    return md_path
