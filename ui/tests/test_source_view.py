"""Guardrails tab: the served source must be the file on disk, and nothing else is served."""

from __future__ import annotations

import http.client
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(UI_DIR))

import server  # noqa: E402

ROOT = UI_DIR.parent
SOURCE = ROOT / "src" / "triage" / "guardrails.py"


def disk_lines() -> list[str]:
    text = SOURCE.read_bytes().decode("utf-8")
    lines = text.split("\n")
    if text.endswith("\n"):
        lines.pop()
    return lines


class LocalServer:
    def __enter__(self) -> "LocalServer":
        self.httpd = server.ThreadingHTTPServer((server.HOST, 0), server.Handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path: str) -> tuple[int, bytes]:
        conn = http.client.HTTPConnection(server.HOST, self.port, timeout=10)
        try:
            conn.request("GET", path, headers={"Host": f"127.0.0.1:{self.port}"})
            res = conn.getresponse()
            return res.status, res.read()
        finally:
            conn.close()


class ServedSource(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        with LocalServer() as srv:
            status, body = srv.get("/api/source")
        cls.status = status
        cls.payload = json.loads(body)

    def test_fixed_path(self) -> None:
        self.assertEqual(server.GUARDRAILS_SOURCE, SOURCE)

    def test_text_equals_file_on_disk(self) -> None:
        self.assertEqual(self.status, 200)
        self.assertTrue(self.payload["found"])
        self.assertEqual(self.payload["name"], "guardrails.py")
        self.assertEqual(self.payload["text"], SOURCE.read_bytes().decode("utf-8"))

    def test_line_count_and_first_last_lines(self) -> None:
        text = self.payload["text"]
        lines = text.split("\n")
        if text.endswith("\n"):
            lines.pop()
        expected = disk_lines()
        self.assertEqual(len(lines), len(expected))
        self.assertEqual(len(lines), SOURCE.read_bytes().count(b"\n"))
        self.assertEqual(lines[0], expected[0])
        self.assertEqual(lines[-1], expected[-1])

    def test_jumps_point_at_the_named_lines(self) -> None:
        lines = disk_lines()
        names = [j["name"] for j in self.payload["jumps"]]
        self.assertEqual(names, [n for n in server.JUMP_NAMES if any(n in line for line in lines)])
        for jump in self.payload["jumps"]:
            line = lines[jump["line"] - 1]
            self.assertIn(jump["name"], line)
            self.assertRegex(line, rf"^(?:async\s+)?(?:def|class)\s+{jump['name']}\b|^{jump['name']}\s*[:=]")

    def test_missing_name_is_left_out(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "guardrails.py"
            path.write_text("def check_tool_call():\n    pass\n", encoding="utf-8")
            payload = server.source_payload(path)
        self.assertEqual(payload["jumps"], [{"name": "check_tool_call", "line": 1}])

    def test_missing_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = server.source_payload(Path(tmp) / "guardrails.py")
        self.assertEqual(payload, {"name": "guardrails.py", "found": False})
        js = (UI_DIR / "static" / "app.js").read_text(encoding="utf-8")
        self.assertIn('"Source file not found"', js)


class OtherPathsRejected(unittest.TestCase):
    def test_rejected(self) -> None:
        with LocalServer() as srv:
            for path in ("/api/source?path=src/triage/agent.py", "/api/source?file=guardrails.py",
                         "/api/source?x", "/api/source/guardrails.py", "/api/source/../triage/agent.py",
                         "/api/guardrails", "/src/triage/guardrails.py",
                         "/static/../../src/triage/guardrails.py", "/static/..%2f..%2fsrc/triage/guardrails.py"):
                status, body = srv.get(path)
                self.assertIn(status, (400, 404), path)
                self.assertNotIn(b"def check_tool_call", body, path)


class TabMarkup(unittest.TestCase):
    def test_no_plain_language_list(self) -> None:
        html = (UI_DIR / "static" / "index.html").read_text(encoding="utf-8")
        panel = html.split('id="tab-guardrails"', 1)[1].split("</section>", 1)[0]
        for needle in ("<ul", "<ol", "<li", "<p", "guard-list"):
            self.assertNotIn(needle, panel)
        everything = "".join(p.read_text(encoding="utf-8") for p in
                             (UI_DIR / "static" / "index.html", UI_DIR / "static" / "app.js",
                              UI_DIR / "static" / "app.css"))
        for sentence in ("Refuses requests to restart", "Read-only tools only", "Limits model turns",
                         "Treats tool output as untrusted", "A report cannot cite flagged evidence",
                         "Every report is a draft", "guard-list"):
            self.assertNotIn(sentence, everything)

    def test_code_does_not_wrap(self) -> None:
        css = (UI_DIR / "static" / "app.css").read_text(encoding="utf-8")
        rule = css.split(".src-line .code {", 1)[1].split("}", 1)[0]
        self.assertIn("white-space: pre;", rule)
        view = css.split(".src-view {", 1)[1].split("}", 1)[0]
        self.assertIn("overflow: auto;", view)


if __name__ == "__main__":
    unittest.main()
