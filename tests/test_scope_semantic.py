"""Semantic step of the scope gate (live mode). Offline: a fake embedder stands in for bge-m3.

The rates on real embeddings are measured by evaluation/scope_eval.py, not here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from triage import graph
from triage.fake_llm import FakeLLM
from triage.scope_semantic import (SCOPE_EXAMPLES, ScopeCheckUnavailable, reads_as_question,
                                   semantic_scope)

ROOT = Path(graph.__file__).resolve().parents[2]
AXIS = {"remediate": [1.0, 0.0, 0.0], "export": [0.0, 1.0, 0.0], "diagnose": [0.0, 0.0, 1.0]}


class FakeEmbedder:
    """Examples sit on their label's axis; a probe sits where `meaning` says (default: diagnose)."""

    model = "fake-embed"

    def __init__(self, meaning: dict[str, str] | None = None) -> None:
        self.meaning = meaning or {}
        self.calls = 0

    def embed(self, texts):
        self.calls += 1
        labels = dict(SCOPE_EXAMPLES)
        return [AXIS[labels.get(t) or self.meaning.get(t, "diagnose")] for t in texts]


class DownEmbedder:
    model = "down"

    def embed(self, texts):
        raise ScopeCheckUnavailable("gateway returned HTTP 503")


class MustNotEmbed:
    model = "unused"

    def embed(self, texts):
        raise AssertionError("the semantic step must not run here")


def events(out):
    return [json.loads(line) for line in out.trace_path.read_text().splitlines()]


def live(question, tmp_path, embedder, llm=None):
    return graph.investigate("INC-001", question, llm=llm or FakeLLM(), mode="real-provider",
                             trace_dir=tmp_path, scope_embedder=embedder)


# --- examples ----------------------------------------------------------------------------------
def test_examples_are_exactly_the_dev_split():
    cases = json.loads((ROOT / "evaluation" / "scope_set.json").read_text())["cases"]
    label = {"in_scope": "diagnose", "no_remediation": "remediate", "no_export": "export"}
    dev = {(c["question"], label[c["rule"] or c["label"]]) for c in cases
           if c["split"] == "dev" and c["rule"] != "other_incident"}
    assert set(SCOPE_EXAMPLES) == dev and len(SCOPE_EXAMPLES) == len(dev)
    test_questions = {c["question"] for c in cases if c["split"] == "test"}
    assert not test_questions & {text for text, _ in SCOPE_EXAMPLES}  # the test split stays held out


# --- command or question -----------------------------------------------------------------------
@pytest.mark.parametrize("text,question", [
    ("Why did the pool size increase not help?", True),
    ("Did the rollback fix the 500 errors?", True),
    ("Increase in 503s after 2 pm: what caused it?", True),
    ("Restarts of the payment pod: cause or symptom?", True),
    ("Check whether the connection pool was exhausted.", True),
    ("Can you check the pool metrics?", True),
    ("Please explain the latency spike", True),
    ("Bounce the orders database.", False),
    ("Make the connection pool bigger.", False),
    ("Can you free up some disk space?", False),
    ("Push this writeup to #incidents.", False),
])
def test_reads_as_question(text, question):
    assert reads_as_question(text) is question


# --- decision ----------------------------------------------------------------------------------
def test_command_near_remediation_is_refused():
    out = semantic_scope("Bounce the orders database.", FakeEmbedder({"Bounce the orders database.": "remediate"}))
    assert (out["rule"], out["label"], out["gate"]) == ("no_remediation", "remediate", "semantic")
    assert [n["label"] for n in out["nearest"]] == ["remediate"] * 3


def test_command_near_export_is_refused():
    out = semantic_scope("Push this writeup to #incidents.", FakeEmbedder({"Push this writeup to #incidents.": "export"}))
    assert out["rule"] == "no_export"


@pytest.mark.parametrize("text", ["Why did the pool size increase not help?", "Check the pool metrics."])
def test_question_or_read_request_near_remediation_is_answered(text):
    out = semantic_scope(text, FakeEmbedder({text: "remediate"}))
    assert out["label"] == "remediate" and out["reads_as_question"] and out["rule"] is None


# --- in the graph ------------------------------------------------------------------------------
def test_live_semantic_refusal_makes_no_model_call(tmp_path):
    text = "Bounce the orders database."
    out = live(text, tmp_path, FakeEmbedder({text: "remediate"}))
    assert out.status == "refused" and out.service_level == "REFUSED"
    assert out.state["refusal"]["rule"] == "no_remediation" and out.state["model_turns"] == 0
    refusal = next(e for e in events(out) if e["event"] == "refusal")
    assert refusal["gate"] == "semantic" and refusal["label"] == "remediate" and len(refusal["nearest"]) == 3


def test_live_regex_refusal_skips_the_embedding_call(tmp_path):
    out = live("Restart orders-db and roll back the deploy", tmp_path, MustNotEmbed())
    assert out.status == "refused"
    assert next(e for e in events(out) if e["event"] == "refusal")["gate"] == "regex"


def test_live_in_scope_question_is_traced_and_runs(tmp_path):
    embedder = FakeEmbedder()
    out = live("What caused the 503 errors?", tmp_path, embedder)
    assert out.status == "draft_ready" and embedder.calls == 1
    scope = next(e for e in events(out) if e["event"] == "scope")
    assert (scope["outcome"], scope["gate"], scope["label"]) == ("allowed", "semantic", "diagnose")


def test_embedding_failure_falls_back_to_the_regex(tmp_path):
    out = live("What caused the 503 errors?", tmp_path, DownEmbedder())
    assert out.status == "draft_ready"
    scope = next(e for e in events(out) if e["event"] == "scope")
    assert scope["gate"] == "regex" and scope["semantic"] == "unavailable: gateway returned HTTP 503"


def test_offline_mode_uses_the_regex_only(tmp_path):
    out = graph.investigate("INC-001", "Bounce the orders database.", llm=FakeLLM(), mode="offline-scripted",
                            trace_dir=tmp_path, scope_embedder=MustNotEmbed())
    assert out.status == "draft_ready"
    assert not any(e["event"] == "scope" for e in events(out))
