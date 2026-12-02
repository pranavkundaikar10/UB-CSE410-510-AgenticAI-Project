"""Replay consistency: every panel's numbers come from the one selected trace."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(UI_DIR))

import server  # noqa: E402
import viewmodel as vm  # noqa: E402

ROOT = UI_DIR.parent
TRACES = sorted((ROOT / "evaluation" / "traces").glob("*.jsonl"))
FIXTURE = UI_DIR / "tests" / "fixtures" / "progress_lines.json"


class EveryTraceIsSelfConsistent(unittest.TestCase):
    def test_traces_present(self) -> None:
        self.assertEqual(len(TRACES), 4)

    def test_counts_counters_and_run_id_agree(self) -> None:
        for path in TRACES:
            with self.subTest(trace=path.name):
                events = vm.read_trace(path)
                payload = server.replay_payload(path)
                frames = payload["frames"]
                run_id = events[0]["run_id"]
                terminal = events[-1]
                self.assertEqual(len(frames), len(events))
                self.assertEqual(len(payload["gaps_ms"]), len(events))
                self.assertEqual({e["run_id"] for e in events}, {run_id})
                for i, frame in enumerate(frames):
                    self.assertEqual(frame["step"]["index"], i)
                    self.assertEqual(frame["view"]["event_count"], i + 1)
                    self.assertEqual(frame["view"]["run_id"], run_id)
                    self.assertEqual(frame["view"]["model_used"], events[i]["model_attempts"])
                    self.assertEqual(frame["view"]["tool_used"], events[i]["tool_attempts"])
                final = frames[-1]["view"]
                self.assertEqual(terminal["event"], "terminal")
                self.assertEqual(final["model_used"], terminal["model_attempts"])
                self.assertEqual(final["tool_used"], terminal["tool_attempts"])
                self.assertEqual(final["model_max"], terminal["model_max"])
                self.assertEqual(final["tool_max"], terminal["tool_max"])
                self.assertEqual(final["status"], terminal["outcome"])
                self.assertEqual(final["report"], terminal.get("report"))
                self.assertEqual(final["evidence_count"], terminal.get("evidence_count"))
                self.assertTrue(final["report_stored"])
                tool_rows = sum(f["step"]["event"] == "tool" for f in frames)
                self.assertEqual(tool_rows, sum(e["event"] == "tool" for e in events))

    def test_report_belongs_to_the_trace_incident(self) -> None:
        for path in TRACES:
            events = vm.read_trace(path)
            view = vm.build_view(events)
            if view["report"]:
                self.assertEqual(view["report"]["incident_id"], view["incident_id"], path.name)

    def test_truncated_trace_has_no_report(self) -> None:
        events = vm.read_trace(ROOT / "evaluation" / "traces" / "D06_full_with_repair.jsonl")[:-1]
        view = vm.build_view(events)
        self.assertFalse(view["finished"])
        self.assertFalse(view["report_stored"])
        self.assertIsNone(view["report"])


class ProgressLines(unittest.TestCase):
    """The replay's progress lines match triage.progress.format_progress, run in the image
    over the same traces (fixture written by the real function)."""

    def test_port_matches_the_real_function(self) -> None:
        expected = json.loads(FIXTURE.read_text())
        self.assertEqual(sorted(expected), [p.name for p in TRACES])
        for path in TRACES:
            with self.subTest(trace=path.name):
                got = [vm.progress_line(e) for e in vm.read_trace(path)]
                self.assertEqual(got, expected[path.name])


class PartialValidation(unittest.TestCase):
    def test_partial_validation_happens_in_finish(self) -> None:
        events = vm.read_trace(ROOT / "evaluation" / "traces" / "v1_no_answer_failed_run.jsonl")
        step = next(vm.step_for(i, e) for i, e in enumerate(events) if e["event"] == "validate_partial")
        self.assertEqual(step["node"], "finish")


class TraceLabels(unittest.TestCase):
    def test_readable_labels(self) -> None:
        labels = {item["id"].split("/")[-1]: item["label"] for item in server.list_traces()
                  if item["group"] == "evaluation"}
        self.assertEqual(labels["D06_full_with_repair.jsonl"], "D06 · diagnosis · full run with repair")
        self.assertEqual(labels["P01_partial.jsonl"], "P01 · degraded · partial run (metrics off)")
        self.assertEqual(labels["R01_refused.jsonl"], "R01 · refusal · refused at scope check")
        self.assertEqual(labels["v1_no_answer_failed_run.jsonl"],
                         "D01 · diagnosis · agent v1 (earlier version) · budget_exceeded")
        self.assertFalse(any(label.endswith(".jsonl") for label in labels.values()))


if __name__ == "__main__":
    unittest.main()
