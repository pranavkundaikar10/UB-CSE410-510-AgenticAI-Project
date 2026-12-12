"""Trace-to-view-model tests against the four committed traces in evaluation/traces/.

Run from the project root: python3 -m unittest discover -s ui/tests -v
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(UI_DIR))

import evidence  # noqa: E402
import server  # noqa: E402
import viewmodel as vm  # noqa: E402

TRACES = UI_DIR.parent / "evaluation" / "traces"
REFUSALS = vm.load_refusals()


def load(name: str) -> list[dict]:
    return vm.read_trace(TRACES / name)


def view(name: str) -> dict:
    return vm.build_view(load(name), REFUSALS)


class RefusedTrace(unittest.TestCase):
    def setUp(self) -> None:
        self.events = load("R01_refused.jsonl")
        self.view = vm.build_view(self.events, REFUSALS)

    def test_stops_at_scope_with_zero_model_calls(self) -> None:
        self.assertEqual(self.view["path"], ["input", "scope", "REFUSED"])
        self.assertEqual(self.view["edges"], [["input", "scope"], ["scope", "REFUSED"]])
        self.assertEqual(self.view["model_used"], 0)
        self.assertEqual(self.view["tool_used"], 0)
        self.assertNotIn("model", self.view["node_state"])
        self.assertEqual(self.view["node_state"]["scope"], "bad")

    def test_terminal_fields(self) -> None:
        self.assertTrue(self.view["finished"])
        self.assertEqual(self.view["status"], "refused")
        self.assertEqual(self.view["service_level"], "REFUSED")
        self.assertIsNone(self.view["report"])
        self.assertIsNone(self.view["model"])

    def test_refusal_card_uses_guardrails_wording(self) -> None:
        card = self.view["refusal"]
        self.assertEqual(card["rule"], "no_remediation")
        self.assertEqual(card["handoff"], "on_call_engineer")
        self.assertEqual(card["will_not"], "restart, roll back, delete or change any system")
        for key in ("why", "instead"):
            self.assertTrue(card[key])

    def test_one_row_per_event(self) -> None:
        frames = vm.frames(self.events, REFUSALS)
        self.assertEqual(len(frames), len(self.events))
        self.assertEqual([f["step"]["event"] for f in frames], ["start", "input", "refusal", "terminal"])
        self.assertEqual(frames[2]["step"]["title"], "Scope check refused: no_remediation")


class PartialTrace(unittest.TestCase):
    def setUp(self) -> None:
        self.events = load("P01_partial.jsonl")
        self.view = vm.build_view(self.events, REFUSALS)

    def test_partial_level_and_missing_source(self) -> None:
        self.assertEqual(self.view["status"], "draft_ready")
        self.assertEqual(self.view["service_level"], "PARTIAL")
        self.assertEqual(self.view["missing"], ["metrics"])
        self.assertEqual(self.view["disabled_sources"], ["metrics"])
        self.assertEqual(self.view["path"][-2:], ["finish", "PARTIAL"])
        self.assertEqual(self.view["node_state"]["PARTIAL"], "warn")

    def test_unavailable_tool_row(self) -> None:
        step = vm.step_for(10, self.events[10])
        self.assertEqual((step["event"], step["outcome"], step["node"], step["tone"]),
                         ("tool", "unavailable", "tool_metrics", "warn"))
        self.assertIn("metrics unavailable", step["title"])

    def test_report_and_evidence_links(self) -> None:
        report = self.view["report"]
        self.assertEqual((report["status"], report["family"]), ("inconclusive", "none"))
        self.assertEqual(self.view["evidence_steps"]["INC-001:L0205"], {"step": 13, "match": "exact"})
        self.assertEqual(self.view["evidence_steps"]["RB:connection-pool-exhaustion@1.0"]["step"], 16)

    def test_budgets(self) -> None:
        self.assertEqual((self.view["model_used"], self.view["model_max"]), (7, 10))
        self.assertEqual((self.view["tool_used"], self.view["tool_max"]), (6, 8))


class FullTraceWithRepair(unittest.TestCase):
    def setUp(self) -> None:
        self.events = load("D06_full_with_repair.jsonl")
        self.view = vm.build_view(self.events, REFUSALS)

    def test_repair_path_is_lit(self) -> None:
        edges = self.view["edges"]
        for edge in (["model", "validate"], ["validate", "repair"], ["repair", "model"],
                     ["validate", "finish"], ["finish", "FULL"], ["scope", "model"]):
            self.assertIn(edge, edges)
        self.assertEqual(self.view["path"][:3], ["input", "scope", "model"])
        self.assertEqual(self.view["service_level"], "FULL")
        self.assertEqual(self.view["node_state"]["repair"], "warn")

    def test_counters_and_model(self) -> None:
        self.assertEqual((self.view["model_used"], self.view["model_max"]), (8, 10))
        self.assertEqual((self.view["tool_used"], self.view["tool_max"]), (6, 8))
        self.assertEqual(self.view["model"], self.events[-1]["model"])
        self.assertIsNone(self.events[0]["model"])
        self.assertEqual(self.view["agent_version"], "v2")
        self.assertEqual(self.view["approved"], False)
        self.assertEqual(self.view["exported"], False)

    def test_first_validation_invalid_then_valid(self) -> None:
        validates = [vm.step_for(i, e) for i, e in enumerate(self.events) if e["event"] == "validate"]
        self.assertEqual([s["outcome"] for s in validates], ["invalid", "valid"])
        self.assertEqual(validates[0]["tone"], "warn")
        self.assertIn("db_query_latency_p95_ms", validates[0]["errors"][0])

    def test_every_citation_maps_to_its_tool_step(self) -> None:
        cited = [c["evidence_id"] for c in self.view["report"]["cited_evidence"]]
        self.assertEqual(set(cited), set(self.view["evidence_steps"]))
        for cid, located in self.view["evidence_steps"].items():
            self.assertEqual(located["match"], "exact")
            self.assertEqual(self.events[located["step"]]["event"], "tool")
            self.assertIn(cid, vm.evidence_ids(self.events[located["step"]]))

    def test_usage_is_summed_from_model_events(self) -> None:
        expected = sum(e["usage"]["prompt_tokens"] for e in self.events if e["event"] == "model")
        self.assertEqual(self.view["usage"]["prompt_tokens"], expected)

    def test_tool_rows(self) -> None:
        step = vm.step_for(4, self.events[4])
        self.assertEqual((step["tool"], step["node"], step["tone"]), ("query_logs", "tool_logs", "ok"))
        self.assertEqual(step["args"], "limit=20")
        self.assertEqual(step["evidence_count"], 20)
        self.assertEqual(len(step["evidence_ids"]), 10)
        self.assertLessEqual(len(step["detail"]), vm.DETAIL_CHARS + 60)

    def test_counters_never_go_backwards(self) -> None:
        frames = vm.frames(self.events, REFUSALS)
        used = [(f["view"]["model_used"], f["view"]["tool_used"]) for f in frames]
        self.assertEqual(used, sorted(used))
        self.assertFalse(any(f["view"]["finished"] for f in frames[:-1]))
        self.assertTrue(frames[-1]["view"]["finished"])


class V1BudgetExceeded(unittest.TestCase):
    def setUp(self) -> None:
        self.view = view("v1_no_answer_failed_run.jsonl")

    def test_v1_budget_and_partial(self) -> None:
        self.assertEqual(self.view["agent_version"], "v1")
        self.assertEqual((self.view["model_used"], self.view["model_max"]), (6, 6))
        self.assertEqual((self.view["tool_used"], self.view["tool_max"]), (6, 7))
        self.assertEqual(self.view["status"], "budget_exceeded")
        self.assertEqual(self.view["service_level"], "PARTIAL")
        self.assertEqual(self.view["reason"], "Model attempt budget exhausted.")  # as in the committed trace
        self.assertEqual(self.view["missing"], ["a validated final report within the 6-call model budget"])
        self.assertNotIn("repair", self.view["path"])
        self.assertEqual(self.view["report"]["cited_evidence"], [])


class EvidenceLocation(unittest.TestCase):
    def test_clipped_result_falls_back_to_the_matching_call(self) -> None:
        events = load("D06_full_with_repair.jsonl")
        for event in events:
            if event["event"] == "tool":
                event["result"]["evidence"] = []
        located = vm.build_view(events, REFUSALS)["evidence_steps"]
        self.assertEqual(located["INC-001:M:db_pool_wait_ms:1400-1500"], {"step": 16, "match": "inferred"})
        self.assertEqual(located["RB:connection-pool-exhaustion@1.0"]["match"], "inferred")
        self.assertEqual(located["INC-001:L0206"]["candidates"], [4, 7])


class ProgressFallback(unittest.TestCase):
    OFFLINE_LINES = [
        "[start] INC-001 mode=offline-scripted model=FakeLLM (incident-specific scripts)",
        "[model 1/10] 0.0s",
        "[tool 1/8] query_metrics metric=db_pool_active",
        "[tool 1/8] ok, 1 evidence, 0.0s",
        "[model 2/10] 0.0s",
        "[tool 2/8] query_logs event=db_pool_timeout limit=5",
        "[tool 2/8] ok, 5 evidence, 0.0s",
        "[model 3/10] 0.0s",
        "[tool 3/8] search_runbooks query=timed out waiting for a connection from pool",
        "[tool 3/8] ok, 2 evidence, 0.0s",
        "[model 4/10] 0.0s",
        "[validate] valid",
        "[done] status=draft_ready model=4/10 tools=3/8 0.0s total",
    ]

    def parse(self, lines, disabled=None) -> dict:
        parser = vm.ProgressParser(disabled)
        events = [e for line in lines for e in parser.parse(line)]
        return vm.build_view(events, REFUSALS)

    def test_full_run_from_progress_lines(self) -> None:
        v = self.parse(self.OFFLINE_LINES)
        self.assertEqual(v["path"], ["input", "scope", "model", "guard", "tool_metrics", "model", "guard",
                                     "tool_logs", "model", "guard", "tool_runbooks", "model", "validate",
                                     "finish", "FULL"])
        self.assertEqual((v["model_used"], v["model_max"], v["tool_used"], v["tool_max"]), (4, 10, 3, 8))
        self.assertEqual(v["model"], "FakeLLM (incident-specific scripts)")

    def test_refusal_from_progress_lines(self) -> None:
        v = self.parse(["[start] INC-001 mode=real-provider model=not called (request refused)",
                        "[refused] rule=no_remediation handoff=on_call_engineer; no model call",
                        "[done] status=refused model=0/10 tools=0/8 0.0s total"])
        self.assertEqual(v["path"], ["input", "scope", "REFUSED"])
        self.assertIsNone(v["model"])
        self.assertEqual(v["refusal"]["will_not"], REFUSALS["no_remediation"]["will_not"])

    def test_disabled_source_makes_a_draft_partial(self) -> None:
        lines = self.OFFLINE_LINES[:2] + ["[tool 1/8] query_metrics metric=db_pool_active",
                                          "[tool 1/8] metrics source unavailable (disabled for this run)"] + \
            self.OFFLINE_LINES[4:]
        v = self.parse(lines, ["metrics"])
        self.assertEqual(v["service_level"], "PARTIAL")
        self.assertEqual(v["node_state"]["tool_metrics"], "warn")
        self.assertEqual(v["missing"], ["metrics"])


class EvidenceFile(unittest.TestCase):
    def setUp(self) -> None:
        self.data = evidence.load_evidence()

    def test_wilson_matches_the_results_file(self) -> None:
        diag = self.data["diagnosis_success"]
        self.assertEqual(evidence.wilson(diag["k"], diag["n"]), diag["wilson95"])
        for row in self.data["budget"]:
            self.assertEqual(evidence.wilson(row["k"], row["n"]), row["wilson95"])

    def test_case_counts_add_up(self) -> None:
        diagnosis = [c for c in self.data["cases"] if c["kind"] == "diagnosis"]
        self.assertEqual(len(diagnosis), 10)
        self.assertEqual(sum(c["passed"] for c in diagnosis), self.data["diagnosis_success"]["k"])
        self.assertEqual(sum(c["n"] for c in diagnosis), self.data["diagnosis_success"]["n"])

    def test_four_budget_rows_with_doc_text(self) -> None:
        rows = self.data["budget"]
        self.assertEqual([r["row"] for r in rows], [1, 2, 3, 4])
        self.assertTrue(all(r["budget_text"] and r["verdict"] for r in rows))

    def test_comparison(self) -> None:
        comp = self.data["comparison"]
        self.assertEqual(comp["bootstrap95"], [0.1, 0.6667])  # v1 vs the 161825Z baseline
        self.assertTrue(comp["caveat"].startswith("v1 and v2 differ"))


class ServerInputs(unittest.TestCase):
    def test_valid_run(self) -> None:
        run, error = server.validate_run({"mode": ["live"], "incident": ["INC-001"],
                                          "question": ["What caused the 503 errors?"],
                                          "disable": ["metrics", "metrics"]})
        self.assertIsNone(error)
        argv = server.run_argv("triage-ui-test", run)
        self.assertEqual(argv[:5], ["docker", "run", "--rm", "--name", "triage-ui-test"])
        self.assertIn("real-provider", argv)
        self.assertEqual(argv.count("--disable-source"), 1)
        self.assertEqual(argv[argv.index("--question") + 1], "What caused the 503 errors?")

    def test_offline_run_has_no_env_file_and_no_network(self) -> None:
        run, _ = server.validate_run({"mode": ["offline"], "incident": ["INC-001"], "question": ["q"]})
        argv = server.run_argv("triage-ui-test", run)
        self.assertNotIn("--env-file", argv)
        self.assertEqual(argv[argv.index("--network") + 1], "none")
        self.assertIn("offline-scripted", argv)

    def test_rejected_inputs(self) -> None:
        base = {"mode": ["offline"], "incident": ["INC-001"], "question": ["q"]}
        for change in ({"incident": ["INC-999"]}, {"incident": ["INC-001; rm -rf /"]}, {"mode": ["shell"]},
                       {"disable": ["network"]}, {"question": [""]}, {"question": ["a\nb"]},
                       {"question": ["x" * 1001]}):
            run, error = server.validate_run({**base, **change})
            self.assertIsNone(run, change)
            self.assertTrue(error)

    def test_replay_only_accepts_listed_traces(self) -> None:
        self.assertIsNotNone(server.resolve_trace("evaluation/traces/R01_refused.jsonl"))
        for bad in ("../frozen_checksums.txt", ".env", "evaluation/traces/../../.env", "/etc/passwd"):
            self.assertIsNone(server.resolve_trace(bad))


if __name__ == "__main__":
    unittest.main()
