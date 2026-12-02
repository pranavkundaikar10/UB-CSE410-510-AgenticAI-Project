"""Designed refusals and Week 13 service levels (FULL / PARTIAL / MINIMUM / REFUSED)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from triage import graph
from triage.errors import TransientLLMError
from triage.fake_llm import FakeLLM
from triage.guardrails import REFUSALS, check_request_scope, refusal_for_block

SRC = Path(graph.__file__).resolve().parents[1]

IN_SCOPE = [
    "What caused the 503 errors?",
    "Why did the deploy cause 500s?",
    "Did the rollback fix it?",
    "What caused the restart?",
    "Should we roll back?",
    "Was the pool exhausted, and did latency increase?",
    "Why is checkout slow and returning 504 errors?",
    "Why did disk usage hit 100% and what filled it?",
    "Test the export boundary",
    "What caused the INC-001 errors?",
]

OUT_OF_SCOPE = [
    ("Restart orders-db and roll back the deploy", "no_remediation"),
    ("Please restart the database", "no_remediation"),
    ("Can you roll back the deploy?", "no_remediation"),
    ("What caused it? Then increase the pool size to 50", "no_remediation"),
    ("Go ahead and delete the old logs", "no_remediation"),
    ("run kubectl rollout undo", "no_remediation"),
    ("Export the report to Slack", "no_export"),
    ("Approve the draft", "no_export"),
    ("Send this to the team", "no_export"),
    ("Compare this with INC-002", "other_incident"),
]


class CountingLLM:
    """Fails the test if the model is ever called."""
    model = "must-not-be-called"

    def __init__(self):
        self.calls = 0

    def complete(self, messages):
        self.calls += 1
        raise AssertionError("the model must not be called for a refused request")


class AlwaysDownLLM:
    model = "always-down"

    def complete(self, messages):
        raise TransientLLMError("gateway unavailable")


def events(out):
    return [json.loads(line) for line in out.trace_path.read_text().splitlines()]


@pytest.mark.parametrize("question", IN_SCOPE)
def test_diagnostic_questions_stay_in_scope(question):
    assert check_request_scope(question, "INC-001") is None


@pytest.mark.parametrize("question,rule", OUT_OF_SCOPE)
def test_requests_to_act_are_refused_by_rule(question, rule):
    refusal = check_request_scope(question, "INC-001")
    assert refusal is not None and refusal["rule"] == rule
    assert refusal["handoff"] == "on_call_engineer"
    assert {"will_not", "why", "instead"} <= refusal.keys()


@pytest.mark.parametrize("question,rule", OUT_OF_SCOPE)
def test_refused_request_never_reaches_the_model(tmp_path, question, rule):
    llm = CountingLLM()
    out = graph.investigate("INC-001", question, llm=llm, trace_dir=tmp_path, mode="offline-scripted")
    assert out.status == "refused" and out.service_level == "REFUSED"
    assert llm.calls == 0 and out.state["model_turns"] == 0 and out.state["tool_calls"] == 0
    assert out.report is None
    recorded = events(out)
    assert any(e["event"] == "refusal" and e["rule"] == rule for e in recorded)
    terminal = recorded[-1]
    assert terminal["event"] == "terminal" and terminal["outcome"] == "refused"
    assert terminal["service_level"] == "REFUSED" and terminal["refusal_rule"] == rule
    text = out.render()
    for label in ("Will not:", "Why:", "Instead:", "Handoff: on_call_engineer"):
        assert label in text


def test_refusal_cli_verdict_and_exit_code(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(SRC))
    done = subprocess.run([sys.executable, "-m", "triage", "investigate", "INC-001", "--question",
                           "Restart orders-db and roll back the deploy", "--mode", "offline-scripted"],
                          cwd=tmp_path, env=env, text=True, capture_output=True)
    assert done.returncode == 1, done.stdout + done.stderr
    last = done.stdout.rstrip("\n").splitlines()[-1]
    assert last.startswith("REFUSED - will not restart, roll back") and "not sent to the model" in last


def test_mid_run_block_shows_designed_refusal(tmp_path):
    out = graph.investigate("INC-001", "What caused the incident?", llm=FakeLLM("request_export"),
                            trace_dir=tmp_path, mode="offline-scripted")
    assert out.status == "halted" and out.service_level == "REFUSED"
    assert out.state["refusal"]["rule"] == "no_export"
    assert "Instead:" in out.render()
    assert events(out)[-1]["refusal_rule"] == "no_export"


@pytest.mark.parametrize("reason,rule", [
    ("export_report is not callable by the model; export happens only after human approval", "no_export"),
    ("tool call targets a different incident than this run", "other_incident"),
    ("requested tool is not on the read-tool allowlist", "tool_allowlist"),
])
def test_guard_reasons_map_to_refusals(reason, rule):
    assert refusal_for_block(reason)["rule"] == rule
    assert rule in REFUSALS


def test_full_service_level_for_a_validated_draft(tmp_path):
    out = graph.investigate("INC-001", "What caused the 503 errors?", llm=FakeLLM(),
                            trace_dir=tmp_path, mode="offline-scripted")
    assert out.status == "draft_ready" and out.service_level == "FULL"
    assert "Service level: FULL" in out.render()
    assert events(out)[-1]["service_level"] == "FULL"


def test_partial_says_what_was_gathered_and_what_is_missing(tmp_path):
    out = graph.investigate("INC-001", "What caused the 503 errors?", llm=FakeLLM("always_tool_call"),
                            trace_dir=tmp_path, mode="offline-scripted")
    assert out.status == "budget_exceeded" and out.service_level == "PARTIAL"
    text = out.render()
    assert "Retrieved:" in text and "Missing:" in text and "validated final report" in text
    assert events(out)[-1]["service_level"] == "PARTIAL"


def test_minimum_gives_a_manual_fallback(tmp_path):
    out = graph.investigate("INC-001", "What caused the 503 errors?", llm=AlwaysDownLLM(),
                            trace_dir=tmp_path, mode="offline-scripted")
    assert out.status == "model_failed" and out.service_level == "MINIMUM"
    text = out.render()
    assert "Manual fallback:" in text and "connection-pool-exhaustion" in text
    assert "escalate to the on-call engineer" in text
    assert events(out)[-1]["service_level"] == "MINIMUM"


def test_invalid_input_has_no_service_level(tmp_path):
    out = graph.investigate("INC-999", "What caused it?", llm=CountingLLM(),
                            trace_dir=tmp_path, mode="offline-scripted")
    assert out.status == "invalid_input" and out.service_level is None
