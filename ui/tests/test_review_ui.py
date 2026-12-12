"""Human review in the UI: review events in the view model, and the POST /api/review checks.

The two fixture traces were recorded offline (scripted model) with the real graph: one paused
FULL draft that a person approved and one that a person rejected. No Docker is started here.
Run from the project root: python3 -m unittest discover -s ui/tests -v
"""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

UI_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(UI_DIR))

import server  # noqa: E402
import viewmodel as vm  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
REFUSALS = vm.load_refusals()


def trace(name: str) -> list[dict]:
    return vm.read_trace(FIXTURES / name)


def paused(events: list[dict]) -> list[dict]:
    """The trace as it stood before the decision: up to the awaiting_review event."""
    cut = next(i for i, e in enumerate(events) if e.get("outcome") == "awaiting_review")
    return events[: cut + 1]


class ReviewView(unittest.TestCase):
    def test_paused_run_waits_at_review(self) -> None:
        view = vm.build_view(paused(trace("review_approved.jsonl")), REFUSALS)
        self.assertTrue(view["finished"])
        self.assertTrue(view["awaiting_review"])
        self.assertEqual((view["status"], view["service_level"]), ("awaiting_review", "FULL"))
        self.assertEqual(view["path"][-3:], ["finish", "FULL", "review"])
        self.assertEqual(view["node_state"]["review"], "wait")
        self.assertRegex(view["report_sha256"], r"^[0-9a-f]{64}$")
        self.assertIsNotNone(view["report"])
        self.assertFalse(view["approved"])

    def test_approved_run_ends_exported(self) -> None:
        events = trace("review_approved.jsonl")
        view = vm.build_view(events, REFUSALS)
        self.assertFalse(view["awaiting_review"])
        self.assertEqual(view["status"], "exported")
        self.assertEqual(view["service_level"], "FULL")
        self.assertEqual(view["path"][-4:], ["FULL", "review", "approved", "EXPORTED"])
        self.assertTrue(view["approved"] and view["exported"])
        self.assertEqual(view["review"]["reviewer"], "Reviewer A")
        run_id = events[0]["run_id"]
        self.assertEqual(view["export_path"], f"output/reports/{run_id}.md")
        titles = [vm.step_for(i, e)["title"] for i, e in enumerate(events[-3:])]
        self.assertEqual(titles[0], "Human review: approved by Reviewer A")
        self.assertEqual(titles[1], f"Exported to output/reports/{run_id}.md")
        self.assertEqual(vm.describe_trace(events)["summary"], "full run · exported")

    def test_rejected_run_keeps_its_level_and_reason(self) -> None:
        events = trace("review_rejected.jsonl")
        view = vm.build_view(events, REFUSALS)
        self.assertEqual((view["status"], view["service_level"]), ("rejected", "FULL"))
        self.assertEqual(view["path"][-2:], ["review", "REJECTED"])
        self.assertEqual(view["node_state"]["REJECTED"], "warn")
        self.assertEqual(view["review"], {"decision": "reject", "reviewer": "Reviewer A", "reason": "wrong metric"})
        self.assertIsNone(view["export_path"])
        self.assertFalse(view["exported"])

    def test_every_review_node_is_drawn(self) -> None:
        js = (UI_DIR / "static" / "app.js").read_text()
        for node in ("review", "approved", "EXPORTED", "EXPORT_BLOCKED", "REJECTED", "EXPIRED"):
            self.assertRegex(js, rf"\n  {node}: \{{ x: ")
        for node in set(vm.REVIEW_NODES.values()) | {"approved"}:
            self.assertIn(f"{node}: {{", js)
        for a, b in (("FULL", "review"), ("PARTIAL", "review"), ("review", "approved"), ("review", "REJECTED"),
                     ("review", "EXPIRED"), ("approved", "EXPORTED"), ("approved", "EXPORT_BLOCKED")):
            self.assertIn(f'["{a}", "{b}"]', js)
        self.assertNotIn('["MINIMUM", "review"]', js)
        self.assertNotIn('["REFUSED", "review"]', js)


class ReviewRequest(unittest.TestCase):
    RUN_ID = trace("review_approved.jsonl")[0]["run_id"]

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = Path(tmp.name)
        patcher = mock.patch.object(server, "LOGS_DIR", self.logs)
        patcher.start()
        self.addCleanup(patcher.stop)
        (self.logs / f"{self.RUN_ID}.jsonl").write_text((FIXTURES / "review_approved.jsonl").read_text())

    def body(self, **kw) -> dict:
        return {"run_id": self.RUN_ID, "decision": "approve", "reviewer": "Reviewer A", **kw}

    def test_valid_requests(self) -> None:
        review, error = server.validate_review(self.body(reviewer="  Ann  "))
        self.assertIsNone(error)
        self.assertEqual(review["reviewer"], "Ann")
        review, error = server.validate_review(self.body(decision="reject", reason="cites the wrong metric"))
        self.assertIsNone(error)

    def test_invalid_requests(self) -> None:
        for body in (self.body(run_id="../../etc/passwd"), self.body(run_id="A" * 32), self.body(decision="edit"),
                     self.body(reviewer=""), self.body(reviewer="x" * 81), self.body(reviewer="a\nb"),
                     self.body(decision="reject"), self.body(decision="reject", reason="   "),
                     self.body(reason="r" * 501), self.body(run_id="0" * 32), [], "approve"):
            review, error = server.validate_review(body)
            self.assertIsNone(review, body)
            self.assertTrue(error)

    def test_review_command_runs_offline_with_logs_and_output(self) -> None:
        review, _ = server.validate_review(self.body(decision="reject", reason="no"))
        argv = server.review_argv("n", review)
        self.assertIn("--network", argv)
        self.assertNotIn("--env-file", argv)
        self.assertIn(f"{server.OUTPUT_DIR}:/app/output", argv)
        self.assertIn(f"{self.logs}:/app/logs", argv)
        self.assertEqual(argv[argv.index(server.IMAGE) + 1:],
                         ["review", self.RUN_ID, "--reviewer", "Reviewer A", "--decision", "reject", "--reason", "no"])

    def test_runs_also_mount_output(self) -> None:
        argv = server.run_argv("n", {"mode": "offline-scripted", "incident": "INC-001", "question": "q", "disable": []})
        self.assertIn(f"{server.OUTPUT_DIR}:/app/output", argv)

    def test_verdicts_include_rejected(self) -> None:
        self.assertTrue(server.VERDICT_RE.match("REJECTED - the reviewer rejected the report; nothing was exported"))


class ReviewEndpoint(unittest.TestCase):
    def setUp(self) -> None:
        self.httpd = server.ThreadingHTTPServer((server.HOST, 0), server.Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.port = self.httpd.server_address[1]

    def post(self, body: bytes, headers: dict) -> tuple[int, dict]:
        conn = http.client.HTTPConnection(server.HOST, self.port, timeout=10)
        conn.request("POST", "/api/review", body=body, headers={"Host": f"127.0.0.1:{self.port}", **headers})
        res = conn.getresponse()
        data = json.loads(res.read())
        conn.close()
        return res.status, data

    def test_refuses_other_origins_and_bad_bodies_without_starting_docker(self) -> None:
        good = json.dumps({"run_id": "0" * 32, "decision": "approve", "reviewer": "A"}).encode()
        with mock.patch.object(server.subprocess, "run") as run:
            status, _ = self.post(good, {"Content-Type": "application/json", "Origin": "http://evil.example"})
            self.assertEqual(status, 403)
            status, _ = self.post(good, {"Content-Type": "text/plain"})
            self.assertEqual(status, 415)
            status, _ = self.post(b"{not json", {"Content-Type": "application/json"})
            self.assertEqual(status, 400)
            status, data = self.post(good, {"Content-Type": "application/json"})
            self.assertEqual((status, data["error"]), (400, "no trace for this run in logs/"))
            run.assert_not_called()

    def test_get_is_not_a_way_to_decide(self) -> None:
        conn = http.client.HTTPConnection(server.HOST, self.port, timeout=10)
        conn.request("GET", "/api/review?run_id=x", headers={"Host": f"127.0.0.1:{self.port}"})
        self.assertEqual(conn.getresponse().status, 404)
        conn.close()


if __name__ == "__main__":
    unittest.main()
