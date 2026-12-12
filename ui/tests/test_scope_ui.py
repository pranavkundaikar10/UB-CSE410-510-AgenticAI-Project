"""Scope check events from the live semantic step, as the UI shows them."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(UI_DIR))

import viewmodel as vm  # noqa: E402

BASE = {"run_id": "r" * 32, "mode": "real-provider", "model_attempts": 0, "tool_attempts": 0,
        "model_max": 10, "tool_max": 8}


def ev(kind: str, outcome: str, **extra) -> dict:
    return {**BASE, "event": kind, "outcome": outcome, **extra}


class ScopeEvents(unittest.TestCase):
    def test_semantic_pass_marks_scope_passed(self) -> None:
        events = [ev("start", "running", incident_id="INC-001"), ev("input", "valid"),
                  ev("scope", "allowed", gate="semantic", label="diagnose", duration_ms=140.0)]
        view = vm.build_view(events, {})
        self.assertEqual(view["path"], ["input", "scope"])
        self.assertEqual(view["node_state"]["scope"], "ok")
        self.assertEqual(vm.step_for(2, events[2])["title"], "Scope check passed (semantic check: diagnose)")
        self.assertEqual(vm.progress_line(events[2]), "[scope] allowed; semantic check: diagnose, 0.1s")

    def test_fallback_is_named(self) -> None:
        step = vm.step_for(0, ev("scope", "allowed", gate="regex", semantic="unavailable: embedding request timed out"))
        self.assertIn("keyword rules only", step["title"])
        self.assertIn("timed out", step["title"])

    def test_semantic_refusal_says_so(self) -> None:
        events = [ev("start", "running", incident_id="INC-001"), ev("input", "valid"),
                  ev("refusal", "refused", rule="no_remediation", handoff="on_call_engineer", gate="semantic",
                     label="remediate"),
                  ev("terminal", "refused", service_level="REFUSED", refusal_rule="no_remediation", report=None)]
        view = vm.build_view(events, vm.load_refusals())
        self.assertEqual(view["service_level"], "REFUSED")
        self.assertEqual(view["refusal"]["rule"], "no_remediation")
        self.assertEqual(vm.step_for(2, events[2])["title"], "Scope check refused (semantic check): no_remediation")
        self.assertEqual(view["scope_gate"]["gate"], "semantic")

    def test_refusal_card_names_the_step(self) -> None:
        nearest = [{"example": "Restart orders-db.", "label": "remediate", "similarity": 0.7}] * 4
        semantic = vm.build_view([ev("refusal", "refused", rule="no_remediation", gate="semantic",
                                     label="remediate", nearest=nearest)], {})
        self.assertEqual(semantic["scope_gate"], {"gate": "semantic", "label": "remediate",
                                                  "nearest": ["Restart orders-db."] * 3})
        old = vm.build_view([ev("refusal", "refused", rule="no_export", handoff="on_call_engineer")], {})
        self.assertEqual(old["scope_gate"]["gate"], "regex")  # traces from before the semantic step
        self.assertIsNone(vm.build_view([ev("input", "valid")], {})["scope_gate"])
        js = (UI_DIR / "static" / "app.js").read_text()
        self.assertIn("Refused by", js)
        self.assertIn("the meaning check runs in Live mode", js)


if __name__ == "__main__":
    unittest.main()
