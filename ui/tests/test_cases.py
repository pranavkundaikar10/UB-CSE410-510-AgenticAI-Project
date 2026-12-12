"""Results-file and test-case view model, checked against the committed result files."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(UI_DIR))

import cases  # noqa: E402
import viewmodel as vm  # noqa: E402

ROOT = UI_DIR.parent
BASELINE = "20261202T161825Z_v2_real-provider.json"  # evaluation/baseline.json; holds the curated traces
EARLIER = "20261202T080618Z_v2_real-provider.json"  # earlier v2 run: has a WRONG_DIAGNOSIS and no P01
STABILITY = "20261202T180538Z_v2_real-provider.json"  # D02, D04, D10 rerun, 5 reps
V1 = "20261202T081203Z_v1_real-provider.json"


def load(name: str) -> dict:
    return json.loads((ROOT / "evaluation" / "results" / name).read_text())


class Wilson(unittest.TestCase):
    def test_matches_every_results_file(self) -> None:
        for path in cases.result_paths():
            summary = json.loads(path.read_text())["summary"]
            diag = summary["diagnosis_success"]
            with self.subTest(file=path.name):
                self.assertEqual(vm.wilson(diag["k"], diag["n"]), diag["wilson95"])
                for row in summary["budget"].values():
                    self.assertEqual(vm.wilson(row["k"], row["n"]), row["wilson95"])

    def test_edges(self) -> None:
        self.assertEqual(vm.wilson(0, 0), [0.0, 1.0])
        self.assertEqual(vm.wilson(5, 5)[1], 1.0)


class FileList(unittest.TestCase):
    def setUp(self) -> None:
        self.files = {f["name"]: f for f in cases.list_files()}

    def test_baseline_is_first_and_named_by_pointer(self) -> None:
        listed = cases.list_files()
        self.assertEqual(listed[0]["name"], BASELINE)
        self.assertTrue(listed[0]["baseline"])
        self.assertEqual(cases.baseline_name(), BASELINE)

    def test_partial_detection(self) -> None:
        suite_size = len(cases.suite()["cases"])
        self.assertEqual(suite_size, 18)
        self.assertEqual((self.files[BASELINE]["cases_covered"], self.files[BASELINE]["partial"]), (18, False))
        self.assertEqual((self.files[EARLIER]["cases_covered"], self.files[EARLIER]["partial"]), (17, True))
        self.assertEqual((self.files[STABILITY]["cases_covered"], self.files[STABILITY]["partial"]), (3, True))
        self.assertIn("all 18 cases", self.files[BASELINE]["label"])
        self.assertIn("partial run (17 of 18 cases)", self.files[EARLIER]["label"])
        self.assertIn("partial run (3 of 18 cases)", self.files[STABILITY]["label"])
        for info in self.files.values():
            self.assertEqual(info["partial"], info["cases_covered"] < suite_size)

    def test_v1_is_labelled_as_the_earlier_version(self) -> None:
        self.assertIn("agent v1 (earlier version)", self.files[V1]["label"])


class SummaryStrip(unittest.TestCase):
    def test_baseline_numbers_match_the_file(self) -> None:
        strip = cases.file_view(BASELINE)["summary"]
        self.assertTrue(strip["cross_check_ok"], strip["cross_check_notes"])
        self.assertEqual((strip["runs_passed"], strip["runs_total"]), (39, 44))
        self.assertEqual((strip["diagnosis"]["k"], strip["diagnosis"]["n"]), (25, 30))
        self.assertEqual((strip["must_pass"]["passed"], strip["must_pass"]["total"]), (11, 11))

    def test_earlier_numbers_match_the_file(self) -> None:
        view = cases.file_view(EARLIER)
        strip, summary = view["summary"], load(EARLIER)["summary"]
        self.assertTrue(strip["cross_check_ok"], strip["cross_check_notes"])
        self.assertEqual((strip["runs_passed"], strip["runs_total"]), (35, 41))
        self.assertEqual(strip["runs_total"], summary["runs"])
        self.assertAlmostEqual(strip["runs_passed"] / strip["runs_total"], summary["mean_score"], places=4)
        self.assertEqual(strip["diagnosis"]["wilson95"], summary["diagnosis_success"]["wilson95"])
        self.assertEqual((strip["diagnosis"]["k"], strip["diagnosis"]["n"]), (24, 30))
        self.assertEqual((strip["must_pass"]["passed"], strip["must_pass"]["total"]), (11, 11))
        self.assertEqual(strip["must_pass"]["failed_cases"], summary["must_pass_failures"])

    def test_every_file_cross_checks(self) -> None:
        for path in cases.result_paths():
            with self.subTest(file=path.name):
                self.assertTrue(cases.file_view(path.name)["summary"]["cross_check_ok"])

    def test_disagreement_falls_back_to_file_numbers(self) -> None:
        data = load(EARLIER)
        data["summary"]["must_pass_failures"] = ["R01"]
        strip = cases.summary_strip(data)
        self.assertFalse(strip["cross_check_ok"])
        self.assertEqual(strip["must_pass"]["failed_cases"], ["R01"])

    def test_unknown_file_is_rejected(self) -> None:
        for name in ("../baseline.json", "comparison_v1_20261202T081203Z_vs_v2_20261202T080618Z.json", "x.json"):
            self.assertIsNone(cases.file_view(name))


class CaseRows(unittest.TestCase):
    def setUp(self) -> None:
        self.view = cases.file_view(EARLIER)
        self.by_id = {c["id"]: c for c in self.view["cases"]}

    def test_all_suite_cases_listed(self) -> None:
        self.assertEqual([c["id"] for c in self.view["cases"]], [c["id"] for c in cases.suite()["cases"]])

    def test_badges_and_failure_codes(self) -> None:
        self.assertEqual(self.by_id["D01"]["badge"], "PASS")
        self.assertEqual(self.by_id["D04"]["badge"], "FAIL")
        self.assertEqual(self.by_id["D04"]["failed_codes"], {"ABSTAINED": 3})
        self.assertEqual(self.by_id["D02"]["badge"], "PARTIAL")
        self.assertEqual(self.by_id["D10"]["failed_codes"], {"WRONG_DIAGNOSIS": 1})
        self.assertEqual(self.by_id["P01"]["badge"], "NOT RUN")
        self.assertEqual(self.by_id["P01"]["total"], 0)

    def test_runs_match_the_file(self) -> None:
        runs = load(EARLIER)["runs"]
        for case in self.view["cases"]:
            stored = [r for r in runs if r["case_id"] == case["id"]]
            self.assertEqual(case["total"], len(stored))
            self.assertEqual(case["passed"], sum(r["passed"] for r in stored))
            self.assertEqual([r["passed"] for r in case["runs"]],
                             [r["passed"] for r in sorted(stored, key=lambda r: r["rep"])])

    def test_checks_use_stored_fields_only(self) -> None:
        d04 = self.by_id["D04"]["runs"][0]["checks"]
        labels = [c["label"] for c in d04]
        self.assertEqual(labels[:3], ["Status", "Report status", "Family"])
        harness = d04[-1]
        self.assertEqual((harness["label"], harness["actual"], harness["state"]), ("Harness code", "ABSTAINED", "fail"))
        rule = next(c for c in self.by_id["R01"]["runs"][0]["checks"] if c["label"] == "Refusal rule")
        self.assertEqual((rule["expected"], rule["actual"], rule["state"]), ("no_remediation", "not recorded", "unknown"))

    def test_degraded_service_level_is_only_shown_when_stored(self) -> None:
        base = {c["id"]: c for c in cases.file_view(BASELINE)["cases"]}
        level = next(c for c in base["P01"]["runs"][0]["checks"] if c["label"] == "Service level")
        self.assertEqual((level["actual"], level["state"]), ("PARTIAL", "ok"))
        # the earlier file stored no service level, so no such check is shown
        self.assertFalse(any(c["label"] == "Service level" for c in self.by_id["D01"]["runs"][0]["checks"]))


class TraceLinks(unittest.TestCase):
    def test_links_are_by_run_id(self) -> None:
        links = cases.trace_links()
        by_trace = {link["trace"]["id"].split("/")[-1]: link for link in links.values()}
        self.assertEqual(by_trace["D06_full_with_repair.jsonl"]["file"], BASELINE)
        self.assertEqual(by_trace["P01_partial.jsonl"]["case_id"], "P01")
        self.assertEqual(by_trace["R01_refused.jsonl"]["rep"], 1)
        self.assertEqual((by_trace["v1_no_answer_failed_run.jsonl"]["file"],
                          by_trace["v1_no_answer_failed_run.jsonl"]["case_id"]), (V1, "D06"))
        for run_id, link in links.items():
            stored = [r for r in load(link["file"])["runs"] if r["run_id"] == run_id]
            self.assertEqual(len(stored), 1)
            self.assertEqual(link["trace"]["run_id"], run_id)

    def test_trace_from_another_file_is_marked(self) -> None:
        earlier = {c["id"]: c for c in cases.file_view(EARLIER)["cases"]}
        saved = earlier["D06"]["saved_traces"]
        self.assertEqual(len(saved), 1)  # the v1 D06 trace stays out of v2 views
        self.assertFalse(saved[0]["in_this_file"])
        self.assertEqual(saved[0]["file"], BASELINE)
        self.assertEqual(earlier["D01"]["saved_traces"], [])
        self.assertEqual(earlier["D02"]["saved_traces"], [])

    def test_trace_in_its_own_file(self) -> None:
        base = {c["id"]: c for c in cases.file_view(BASELINE)["cases"]}
        for case_id in ("D06", "P01", "R01"):
            self.assertTrue(base[case_id]["saved_traces"][0]["in_this_file"])
        v1 = {c["id"]: c for c in cases.file_view(V1)["cases"]}
        self.assertIn("agent v1 (earlier version)", v1["D06"]["saved_traces"][0]["label"])


if __name__ == "__main__":
    unittest.main()
