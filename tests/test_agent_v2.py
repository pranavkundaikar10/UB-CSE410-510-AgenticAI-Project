"""v2: 10 model turns, 8 tool calls, and a report deadline enforced in code (v1 keeps it in the prompt)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from triage import graph
from triage.config import AGENT_BUDGETS, ConfigError, get_budget
from triage.fake_llm import FakeLLM
from triage.fixtures_store import get_incident
from triage.llm import build_system_prompt

SRC = Path(graph.__file__).resolve().parents[1]


class SequenceLLM:
    model = "test-sequence"

    def __init__(self, *responses):
        self.responses = list(responses)
        self.seen: list[list[dict]] = []

    def complete(self, messages):
        self.seen.append([dict(m) for m in messages])
        return self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]


def tool(metric="cpu_pct"):
    entry = get_incident("INC-001")
    return json.dumps(dict(type="tool_call", tool="query_metrics", args=dict(
        incident_id="INC-001", metric=metric,
        start=entry.window_start.isoformat(), end=entry.window_end.isoformat())))


def inconclusive():
    return json.dumps(dict(type="final_report", report=dict(incident_id="INC-001",
        status="inconclusive", family="none", summary="Evidence is insufficient.",
        root_cause="Not established.", confidence=0.2)))


def run(tmp_path, llm, version="v2"):
    return graph.investigate("INC-001", "What caused the 503 errors?", llm=llm, trace_dir=tmp_path,
                             mode="offline-scripted", agent_version=version)


def events(out):
    return [json.loads(line) for line in out.trace_path.read_text().splitlines()]


def test_budgets_per_version():
    v1, v2 = AGENT_BUDGETS["v1"], AGENT_BUDGETS["v2"]
    assert (v1.max_model_turns, v1.max_tool_calls, v1.enforce_schedule) == (6, 7, False)
    assert (v2.max_model_turns, v2.max_tool_calls, v2.enforce_schedule) == (10, 8, True)
    assert v2.tool_turns == 8


def test_default_is_v2_and_env_selects(monkeypatch):
    monkeypatch.delenv("TRIAGE_AGENT_VERSION", raising=False)
    assert get_budget().version == "v2"
    monkeypatch.setenv("TRIAGE_AGENT_VERSION", "v1")
    assert get_budget().version == "v1" and get_budget("v2").version == "v2"
    with pytest.raises(ConfigError):
        get_budget("v3")


def test_prompt_rule_differs_only_in_the_budget_rule():
    v1, v2 = build_system_prompt(AGENT_BUDGETS["v1"]), build_system_prompt(AGENT_BUDGETS["v2"])
    assert "submit the report by turn 5" in v1 and "at most 6 model turns and 7 tool calls" in v1
    assert "through model turn 8" in v2 and "at most 10 model turns and 8 tool calls" in v2
    assert v1.split("9. Budgets")[0] == v2.split("9. Budgets")[0]


def test_normal_demo_still_succeeds_under_v2(tmp_path):
    out = run(tmp_path, FakeLLM())
    assert out.status == "draft_ready" and out.report.family == "connection_pool_exhaustion"
    assert "model=5/10, tools=4/8 (agent v2)" in out.render()
    start = events(out)[0]
    assert start["agent_version"] == "v2" and start["enforce_schedule"] is True


def test_budget_line_follows_each_tool_result(tmp_path):
    llm = SequenceLLM(tool(), inconclusive())
    out = run(tmp_path, llm)
    assert out.status == "draft_ready"
    last_user = llm.seen[1][-1]["content"]
    assert "</tool_output>" in last_user
    assert last_user.rstrip().endswith("turn 10 is reserved for one repair.")
    assert last_user.index("[Budget]") > last_user.index("</tool_output>")


def test_v1_shows_no_budget_line(tmp_path):
    llm = SequenceLLM(tool(), inconclusive())
    run(tmp_path, llm, version="v1")
    assert "[Budget]" not in llm.seen[1][-1]["content"]


def test_tools_close_after_turn_8_and_report_still_lands(tmp_path):
    llm = SequenceLLM(*([tool()] * 9), inconclusive())  # asks for a 9th tool on turn 9
    out = run(tmp_path, llm)
    assert out.status == "draft_ready" and out.report.status == "inconclusive"
    assert out.state["tool_calls"] == 8 and out.state["model_turns"] == 10
    recorded = events(out)
    closed = [e for e in recorded if e["event"] == "schedule"]
    assert len(closed) == 1 and closed[0]["model_attempts"] == 8
    assert any(e["event"] == "guard" and e["outcome"] == "tools_closed" for e in recorded)
    assert sum(e["event"] == "tool" for e in recorded) == 8


def test_report_turn_and_repair_turn_are_kept(tmp_path):
    bad = json.dumps(dict(type="final_report", report=dict(incident_id="INC-001",
        status="diagnosed", family="connection_pool_exhaustion", summary="Pool exhausted.",
        root_cause="Pool exhausted.", confidence=0.9,
        cited_evidence=[dict(evidence_id="made-up-id", reason="invented")])))
    llm = SequenceLLM(*([tool()] * 8), bad, inconclusive())
    out = run(tmp_path, llm)
    assert out.status == "draft_ready" and out.state["repairs"] == 1
    assert out.state["model_turns"] == 10


def test_model_that_never_reports_ends_partial_within_budget(tmp_path):
    out = run(tmp_path, FakeLLM("always_tool_call"))
    assert out.status == "budget_exceeded" and out.service_level == "PARTIAL"
    assert out.state["model_turns"] == 10 and out.state["tool_calls"] == 8
    assert "within the 10-call model budget" in out.render()


def test_cli_flag_selects_version(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(SRC))
    env.pop("TRIAGE_AGENT_VERSION", None)
    base = [sys.executable, "-m", "triage", "investigate", "INC-001", "--question",
            "What caused the 503 errors?", "--mode", "offline-scripted", "--quiet",
            "--no-review"]  # --no-review: checks the budget; review is tested in test_review.py
    v2 = subprocess.run(base, cwd=tmp_path, env=env, text=True, capture_output=True)
    v1 = subprocess.run(base + ["--agent-version", "v1"], cwd=tmp_path, env=env, text=True,
                        capture_output=True)
    assert v2.returncode == v1.returncode == 0, v2.stdout + v2.stderr + v1.stdout + v1.stderr
    assert "/10, tools=4/8 (agent v2)" in v2.stdout and "/6, tools=4/7 (agent v1)" in v1.stdout

