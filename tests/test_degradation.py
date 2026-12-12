"""Graceful degradation (Week 13): a data source switched off gives a labelled PARTIAL answer."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from triage import graph
from triage.config import ConfigError, get_disabled_sources
from triage.fake_llm import FakeLLM

SRC = Path(graph.__file__).resolve().parents[1]


def run(tmp_path, disabled, incident="INC-001", llm=None):
    return graph.investigate(incident, "What caused the 503 errors?", llm=llm or FakeLLM(), trace_dir=tmp_path,
                             mode="offline-scripted", agent_version="v2", disabled_sources=disabled)


def events(out):
    return [json.loads(line) for line in out.trace_path.read_text().splitlines()]


def test_parse_sources(monkeypatch):
    monkeypatch.delenv("TRIAGE_DISABLE_SOURCES", raising=False)
    assert get_disabled_sources() == []
    monkeypatch.setenv("TRIAGE_DISABLE_SOURCES", "Metrics, logs")
    assert get_disabled_sources() == ["logs", "metrics"]
    assert get_disabled_sources(["runbooks"]) == ["runbooks"]  # an explicit list wins
    with pytest.raises(ConfigError):
        get_disabled_sources(["traces"])


def test_disabled_source_is_never_read(tmp_path, monkeypatch):
    called = []
    tools = dict(graph.READ_TOOLS)
    from dataclasses import replace
    tools["query_metrics"] = replace(tools["query_metrics"], func=lambda **a: called.append(a))
    monkeypatch.setattr(graph, "READ_TOOLS", tools)
    out = run(tmp_path, ["metrics"])
    assert called == []
    unavailable = [e for e in events(out) if e["event"] == "tool" and e["outcome"] == "unavailable"]
    assert unavailable and all(e["source"] == "metrics" for e in unavailable)
    assert not any(ev.kind == "metric" for ev in out.state["evidence_ledger"].values())


def test_draft_without_a_source_is_partial_and_says_what_is_missing(tmp_path):
    out = run(tmp_path, ["metrics"])
    # Without metrics the scripted diagnosis cannot validate; whatever the outcome, it is not FULL.
    assert out.service_level != "FULL"
    recorded = events(out)
    assert recorded[0]["disabled_sources"] == ["metrics"]
    assert recorded[-1]["missing_sources"] == ["metrics"]
    if out.status == "draft_ready":
        assert out.service_level == "PARTIAL"
        text = out.render()
        assert "Service level: PARTIAL" in text
        assert "Missing: metrics (source unavailable for this run)" in text


def test_inconclusive_draft_with_missing_source_is_partial(tmp_path):
    # INC-005's scripted answer is inconclusive and cites only what it has, so it validates.
    out = run(tmp_path, ["metrics"], incident="INC-005")
    assert out.status == "draft_ready" and out.service_level == "PARTIAL"
    assert events(out)[-1]["service_level"] == "PARTIAL"
    assert "Missing: metrics" in out.render()


def test_nothing_disabled_is_unchanged(tmp_path, monkeypatch):
    monkeypatch.delenv("TRIAGE_DISABLE_SOURCES", raising=False)
    out = run(tmp_path, None)
    assert out.status == "draft_ready" and out.service_level == "FULL"
    assert out.state["disabled_sources"] == []


def test_unknown_source_is_a_config_error(tmp_path):
    out = run(tmp_path, ["traces"])
    assert out.status == "config_error" and out.state["model_turns"] == 0


def test_cli_flag(tmp_path):
    env = dict(os.environ, PYTHONPATH=str(SRC))
    env.pop("TRIAGE_DISABLE_SOURCES", None)
    done = subprocess.run([sys.executable, "-m", "triage", "investigate", "INC-005", "--question",
                           "What caused the incident?", "--mode", "offline-scripted", "--quiet", "--no-review",
                           "--disable-source", "metrics"], cwd=tmp_path, env=env, text=True,
                          capture_output=True)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Service level: PARTIAL" in done.stdout and "Missing: metrics" in done.stdout
    assert done.stdout.rstrip().splitlines()[-1].startswith("SUCCESS (PARTIAL) - ")


def test_verdict_line_marks_partial_success(tmp_path):
    from triage.cli import verdict_line
    partial = run(tmp_path, ["metrics"], incident="INC-005")
    assert verdict_line(partial).startswith("SUCCESS (PARTIAL) - validated inconclusive draft")
    full = run(tmp_path, None)
    assert verdict_line(full).startswith("SUCCESS - validated draft")
