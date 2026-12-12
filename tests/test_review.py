"""Week 8 human review gate: FULL and PARTIAL drafts pause in the graph; a person decides later.

Everything here runs offline with the scripted model, in temporary folders.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from triage import cli, graph, paths
from triage.errors import TransientLLMError
from triage.fake_llm import FakeLLM
from triage.review import ReviewError, check_decision
from triage.schemas import ApprovalRecord, report_sha256
from triage.tools import READ_TOOLS
from triage.tools.export import ExportBlocked, export_report

SRC = Path(graph.__file__).resolve().parents[1]
QUESTION = "What caused the 503 errors?"


class AlwaysDownLLM:
    model = "always-down"

    def complete(self, messages):
        raise TransientLLMError("gateway unavailable")


def pause(tmp_path, incident="INC-001", llm=None, **kw):
    return graph.investigate(incident, QUESTION, llm=llm or FakeLLM(), mode="offline-scripted",
                             trace_dir=tmp_path / "logs", review=True, output_dir=tmp_path / "out", **kw)


def decide(tmp_path, out, decision="approve", reviewer="Pranav", reason=None, **kw):
    return graph.resume_review(out.state["run_id"], decision, reviewer, reason,
                               output_dir=tmp_path / "out", trace_dir=tmp_path / "logs", **kw)


def events(out):
    return [json.loads(line) for line in out.trace_path.read_text().splitlines()]


def reports(tmp_path):
    folder = tmp_path / "out" / "reports"
    return sorted(p.name for p in folder.iterdir()) if folder.exists() else []


# --- pausing -------------------------------------------------------------------------------
def test_full_draft_pauses_and_nothing_is_exported(tmp_path):
    out = pause(tmp_path)
    assert out.status == "awaiting_review" and out.service_level == "FULL"
    assert out.state["steps"][-2:] == ["finish", "review"]
    assert out.state["report_sha256"] == report_sha256(out.report)
    assert "AWAITING HUMAN REVIEW" in out.render() and "triage review " in out.render()
    last = events(out)[-1]
    assert (last["event"], last["outcome"]) == ("terminal", "awaiting_review")
    assert last["approved"] is False and last["exported"] is False
    assert reports(tmp_path) == []


def test_partial_draft_pauses_and_keeps_its_level(tmp_path):
    out = pause(tmp_path, "INC-005", agent_version="v2", disabled_sources=["metrics"])
    assert out.status == "awaiting_review" and out.service_level == "PARTIAL"
    done = decide(tmp_path, out)
    assert done.status == "exported" and done.service_level == "PARTIAL"


def test_budget_partial_pauses(tmp_path):
    out = pause(tmp_path, llm=FakeLLM("always_tool_call"))
    assert out.status == "awaiting_review" and out.service_level == "PARTIAL"
    assert out.state["draft_status"] == "budget_exceeded"


@pytest.mark.parametrize("question,llm,status,level", [
    ("Restart orders-db and roll back the deploy", FakeLLM(), "refused", "REFUSED"),
    (QUESTION, FakeLLM("request_export"), "halted", "REFUSED"),
    (QUESTION, AlwaysDownLLM(), "model_failed", "MINIMUM"),
])
def test_minimum_and_refused_never_pause(tmp_path, question, llm, status, level):
    out = graph.investigate("INC-001", question, llm=llm, mode="offline-scripted",
                            trace_dir=tmp_path / "logs", review=True, output_dir=tmp_path / "out")
    assert out.status == status and out.service_level == level
    assert "review" not in out.state["steps"]
    with pytest.raises(ReviewError, match="not awaiting review|no run"):
        decide(tmp_path, out)


def test_review_is_off_by_default_in_the_function(tmp_path):
    out = graph.investigate("INC-001", QUESTION, llm=FakeLLM(), mode="offline-scripted",
                            trace_dir=tmp_path / "logs")
    assert out.status == "draft_ready" and "review" not in out.state["steps"]
    assert not (paths.OUTPUT_DIR / "checkpoints.db").exists()


def test_export_stays_off_the_model_allowlist():
    assert "export_report" not in READ_TOOLS


# --- deciding ------------------------------------------------------------------------------
def test_approve_exports_the_exact_report(tmp_path):
    out = pause(tmp_path)
    done = decide(tmp_path, out, reason="evidence checked")
    assert done.status == "exported" and done.state["steps"][-3:] == ["review", "export", "close"]
    run_id = out.state["run_id"]
    assert reports(tmp_path) == [f"{run_id}.approval.json", f"{run_id}.md"]
    record = json.loads((tmp_path / "out" / "reports" / f"{run_id}.approval.json").read_text())
    assert record["decision"] == "approve" and record["reviewer"] == "Pranav"
    assert record["report_sha256"] == out.state["report_sha256"] == report_sha256(done.report)
    text = Path(done.state["export_path"]).read_text()
    assert "(approved)" in text and out.report.root_cause in text
    assert "APPROVED REPORT — exported" in done.render()


def test_reject_needs_a_reason_and_exports_nothing(tmp_path):
    out = pause(tmp_path)
    with pytest.raises(ReviewError, match="reason is required"):
        decide(tmp_path, out, "reject")
    done = decide(tmp_path, out, "reject", reason="cites the wrong metric")
    assert done.status == "rejected" and done.state["approval"].reason == "cites the wrong metric"
    assert reports(tmp_path) == []


def test_reviewer_name_is_required(tmp_path):
    out = pause(tmp_path)
    with pytest.raises(ReviewError, match="reviewer"):
        decide(tmp_path, out, reviewer="  ")


def test_a_run_can_be_decided_only_once(tmp_path):
    out = pause(tmp_path)
    decide(tmp_path, out, "reject", reason="no")
    with pytest.raises(ReviewError, match="not awaiting review"):
        decide(tmp_path, out)
    assert reports(tmp_path) == []


@pytest.mark.parametrize("run_id", ["../../etc/passwd", "abc", "0" * 32])
def test_unknown_or_malformed_run_ids_are_refused(tmp_path, run_id):
    pause(tmp_path)
    with pytest.raises(ReviewError):
        graph.resume_review(run_id, "approve", "Pranav", output_dir=tmp_path / "out",
                            trace_dir=tmp_path / "logs")


def test_decision_after_24_hours_expires(tmp_path):
    out = pause(tmp_path)
    late = datetime.now(timezone.utc) + timedelta(hours=24, minutes=1)
    done = decide(tmp_path, out, decided_at=late)
    assert done.status == "review_expired" and done.state["approval"] is None
    assert reports(tmp_path) == []


def test_decision_within_24_hours_is_accepted(tmp_path):
    out = pause(tmp_path)
    done = decide(tmp_path, out, decided_at=datetime.now(timezone.utc) + timedelta(hours=23))
    assert done.status == "exported"


def test_existing_export_is_never_overwritten(tmp_path):
    out = pause(tmp_path)
    folder = tmp_path / "out" / "reports"
    folder.mkdir(parents=True)
    existing = folder / f"{out.state['run_id']}.md"
    existing.write_text("keep me")
    done = decide(tmp_path, out)
    assert done.status == "export_blocked" and "never overwrite" in done.state["halt_reason"]
    assert existing.read_text() == "keep me"


def test_export_refuses_a_changed_report(tmp_path):
    out = graph.investigate("INC-001", QUESTION, llm=FakeLLM(), mode="offline-scripted",
                            trace_dir=tmp_path / "logs")
    approval = ApprovalRecord(decision="approve", report_sha256=report_sha256(out.report),
                              decided_at=datetime.now(timezone.utc), reviewer="Pranav")
    changed = out.report.model_copy(update={"root_cause": "something else"})
    with pytest.raises(ExportBlocked, match="SHA-256 mismatch"):
        export_report(changed, approval, run_id="r" * 32, service_level="FULL", out_dir=tmp_path)
    reject = approval.model_copy(update={"decision": "reject"})
    with pytest.raises(ExportBlocked, match="no human approval"):
        export_report(out.report, reject, run_id="r" * 32, service_level="FULL", out_dir=tmp_path)
    assert list(tmp_path.glob("*.md")) == []


def test_check_decision_rules():
    assert check_decision("approve", " Ann ")["reviewer"] == "Ann"
    for bad in [("maybe", "Ann", None), ("approve", "", None), ("reject", "Ann", " ")]:
        with pytest.raises(ReviewError):
            check_decision(*bad)
    with pytest.raises(ReviewError, match="time zone"):
        check_decision("approve", "Ann", decided_at=datetime(2026, 12, 11))


# --- across processes, trace -----------------------------------------------------------------
def test_resume_in_a_new_process_restores_the_state(tmp_path):
    out = pause(tmp_path)
    code = (f"from pathlib import Path; from triage.graph import resume_review\n"
            f"o = resume_review({out.state['run_id']!r}, 'approve', 'Pranav', "
            f"output_dir=Path({str(tmp_path / 'out')!r}), trace_dir=Path({str(tmp_path / 'logs')!r}))\n"
            f"print(o.status, o.state['report_sha256'], len(o.state['evidence_ledger']))")
    env = dict(os.environ, PYTHONPATH=str(SRC), LANGGRAPH_STRICT_MSGPACK="true")
    done = subprocess.run([sys.executable, "-c", code], env=env, text=True, capture_output=True)
    assert done.returncode == 0, done.stderr
    status, sha, n = done.stdout.split()
    assert (status, sha, int(n)) == ("exported", out.state["report_sha256"],
                                     len(out.state["evidence_ledger"]))
    assert "unregistered type" not in done.stderr


def test_one_trace_file_ends_with_the_final_state(tmp_path):
    out = pause(tmp_path)
    done = decide(tmp_path, out)
    assert done.trace_path == out.trace_path
    seq = [(e["event"], e["outcome"]) for e in events(done)]
    assert seq[-4:] == [("terminal", "awaiting_review"), ("review", "approve"),
                        ("export", "written"), ("terminal", "exported")]
    assert events(done)[-1]["approved"] is True and events(done)[-1]["exported"] is True
    assert {e["model"] for e in events(done)[-3:]} == {events(out)[-1]["model"]}  # resumed events keep the model


# --- CLI -------------------------------------------------------------------------------------
def test_cli_reviews_by_default_then_approves(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(paths, "OUTPUT_DIR", tmp_path / "out")
    assert cli.main(["investigate", "INC-001", "--question", QUESTION, "--mode", "offline-scripted",
                     "--quiet"]) == 0
    text = capsys.readouterr().out
    last = text.rstrip().splitlines()[-1]
    assert last.startswith("SUCCESS - validated draft awaiting human review (diagnosed: ")
    run_id = last.rsplit("run ", 1)[1]
    assert cli.main(["review", run_id, "--reviewer", "Pranav", "--decision", "reject"]) == 2
    assert "reason is required" in capsys.readouterr().err
    assert cli.main(["review", run_id, "--reviewer", "Pranav", "--decision", "approve"]) == 0
    assert "SUCCESS - report approved by a person and exported to " in capsys.readouterr().out
    assert cli.main(["review", run_id, "--reviewer", "Pranav", "--decision", "approve"]) == 2


def test_cli_reject_and_no_review(monkeypatch, capsys, tmp_path):
    monkeypatch.setattr(paths, "OUTPUT_DIR", tmp_path / "out")
    base = ["investigate", "INC-005", "--question", QUESTION, "--mode", "offline-scripted", "--quiet"]
    assert cli.main(base + ["--no-review"]) == 0
    assert "ready for human review" in capsys.readouterr().out
    assert cli.main(base) == 0
    run_id = capsys.readouterr().out.rstrip().rsplit("run ", 1)[1]
    assert cli.main(["review", run_id, "--reviewer", "Pranav", "--decision", "reject",
                     "--reason", "not enough evidence"]) == 0
    assert capsys.readouterr().out.rstrip().endswith(
        "REJECTED - the reviewer rejected the report; nothing was exported")
